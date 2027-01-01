// Runs the alert rules and the weekly digest from the FinOps hub's own Data Factory and posts them to a Teams channel.
//
//   python pipeline/build.py        // after changing rules/
//   az deployment group create -g <hub resource group> -f pipeline/main.bicep -p dataFactoryName=<hub data factory>
//
// One channel per team, using the same team list as row-level security (RLS):
//   python pipeline/build.py channels ../scripts/teams.yaml      // writes channels.local.json (git-ignored: real ids)
//   az deployment group create ... -p @pipeline/channels.local.json
// Pass channels.local.json on every deployment, or the schedules go back to the all-subscriptions channel only. RLS can't
// do this filtering: Data Factory runs every query, and with RLS on it must be in allow_all. So a channel's members are who sees
// its costs: use the same Entra group for the team's channel as for its RLS entry.
//
// Webhook URLs are read at run time from notifications.json in the hub storage account's config container: {"<channel id>": "<url>"}.
// Or from a Key Vault you already have: see keyVaultUri. They're never passed to this template. Never put them in this repo or in
// teams.yaml: anyone who has one can post to the channel.
//
// Adds to the hub, changes nothing in it: one pipeline per rule and channel, and two triggers. No new resources or permissions.
// The triggers are created STOPPED. Start them yourself, and stop them before redeploying (Azure can't update a running
// trigger). Redeploying the FinOps hub itself starts every trigger in its Data Factory, including these.
// Uses the hub's existing Data Explorer connection, so the cluster must be running when a trigger fires.
// Needs Data Factory Contributor on the hub's Data Factory, and the right to deploy to its resource group.
// Hubs with private networking: not supported yet (the web calls run on the public integration runtime).

@description('Required. The FinOps hub\'s Data Factory, in this resource group.')
param dataFactoryName string

@description('Optional. The hub\'s Data Explorer linked service and dataset (same name) and database.')
param dataExplorerConnection string = 'hubDataExplorer'
param databaseName string = 'Hub'

@description('Optional. The hub\'s dataset for JSON files in its config container.')
param configDataset string = 'config'

@description('Optional. File in the config container with the webhook URLs. Don\'t end it in settings.json: the hub reacts to those.')
param webhookFile string = 'notifications.json'

@description('Optional. Read the webhook URLs from this existing Key Vault instead, e.g. https://<name>.vault.azure.net/. Data Factory needs Key Vault Secrets User on it.')
param keyVaultUri string = ''

@description('Optional. With keyVaultUri: name of the secret for the all channel. Team channels add -<channel id>.')
param secretName string = 'notifications-webhook'

type channelType = {
  @description('Lower-case letters, digits and dashes. Used in pipeline names and to find the webhook URL.')
  id: string
  @description('Shown in the message title.')
  name: string
  @description('True sends costs of every subscription, including costs without one.')
  allSubscriptions: bool
  @description('Otherwise: the column that says whose cost it is. Use the same one as in the RLS policy.')
  scopeColumn: 'SubAccountId' | 'x_ResourceGroupName'
  @description('The subscriptions (/subscriptions/<id>) or resource group names to include. A channel with none gets nothing.')
  scopes: string[]
}

@description('Optional. Teams channels to post to. Default: one channel with all subscriptions.')
param channels channelType[] = [{ id: 'all', name: '', allSubscriptions: true, scopeColumn: 'SubAccountId', scopes: [] }]

@description('Optional. Ids of the channels whose Teams workflow saves the weekly report as a file (see save-report-to-files.md).')
param reportChannels string[] = []

@description('Optional. Dashboard to link to from every message.')
param dashboardLink string = ''

@description('Optional. Windows time zone name for the schedule, e.g. Eastern Standard Time.')
param timeZone string = 'UTC'

@description('Optional. Hour of the day to send at. The digest goes out on Tuesdays, so it covers Monday to Sunday.')
@minValue(0)
@maxValue(23)
param hour int = 8

var rules = loadJsonContent('rules.json')
var schedules = ['daily', 'weekly']
var link = replace(replace(dashboardLink, '\\', '%5C'), '\'', '%27')

// A short Teams message without costs.
func notice(title string, text string) string => string({
  type: 'message'
  attachments: [
    {
      contentType: 'application/vnd.microsoft.card.adaptive'
      content: {
        type: 'AdaptiveCard'
        '$schema': 'http://adaptivecards.io/schemas/adaptive-card.json'
        version: '1.5'
        body: [
          { type: 'TextBlock', wrap: true, weight: 'Bolder', color: 'Warning', text: title }
          { type: 'TextBlock', wrap: true, text: text }
        ]
      }
    }
  ]
})

// Where a channel's webhook URL comes from. Missing file, entry or secret: the run fails and the all-costs channel is told.
func getWebhook(name string, channel string, dependsOn array, dataset string, file string, vaultUri string, secret string) object => union({
  name: name
  dependsOn: dependsOn
  policy: { timeout: '0.00:05:00', retry: 2, retryIntervalInSeconds: 30, secureOutput: true }
}, empty(vaultUri) ? {
  type: 'Lookup'
  typeProperties: {
    source: {
      type: 'JsonSource'
      storeSettings: { type: 'AzureBlobFSReadSettings', recursive: false }
      formatSettings: { type: 'JsonReadSettings' }
    }
    dataset: { referenceName: dataset, type: 'DatasetReference', parameters: { fileName: file } }
    firstRowOnly: true
  }
} : {
  type: 'WebActivity'
  typeProperties: {
    method: 'GET'
    url: '${endsWith(vaultUri, '/') ? vaultUri : '${vaultUri}/'}secrets/${secret}${channel == 'all' ? '' : '-${channel}'}?api-version=7.4'
    authentication: { type: 'MSI', resource: 'https://${substring(environment().suffixes.keyvaultDns, 1)}' }
  }
})
func webhookUrl(activity string, channel string, vaultUri string) string => 'activity(\'${activity}\').output${empty(vaultUri) ? '?.firstRow?[\'${channel}\']' : '?.value'}'

// one job = one rule for one channel
var jobs = flatten(map(filter(channels, c => c.allSubscriptions || !empty(c.scopes)), c => map(
  filter(rules, r => c.allSubscriptions || !r.allSubscriptionsOnly),
  r => {
    pipeline: 'notifications_${r.id}${c.id == 'all' ? '' : '_${c.id}'}'
    channel: c.id
    title: '${r.title}${empty(c.name) ? '' : ': ${c.name}'}'
    schedule: r.schedule
    reportToAll: c.id != 'all' && contains(map(channels, x => x.id), 'all') // who hears about a message that can't be delivered
    query: replace(replace(replace(replace(c.allSubscriptions ? r.query : (any(r).?teamQuery ?? r.query),
      '__DASHBOARD_LINK__', link),
      '__REPORT__', contains(reportChannels, c.id) ? 'true' : 'false'),
      '__CHANNEL__', empty(c.name) ? '' : ': ${replace(replace(c.name, '\\', ''), '"', '')}'),
      '__SCOPE__', c.allSubscriptions ? '' : ' | where tolower(${c.scopeColumn}) in (\'${join(map(c.scopes, s => toLower(replace(replace(s, '\\', ''), '\'', ''))), '\', \'')}\')')
  }
)))

resource dataFactory 'Microsoft.DataFactory/factories@2018-06-01' existing = {
  name: dataFactoryName
}

resource pipelines 'Microsoft.DataFactory/factories/pipelines@2018-06-01' = [
  for job in jobs: {
    parent: dataFactory
    name: job.pipeline
    properties: {
      description: job.title
      concurrency: 1
      folder: { name: 'notifications' }
      activities: concat([
        {
          name: 'Run Query'
          description: 'One row per message, no rows when there is nothing to report.'
          type: 'Lookup'
          policy: { timeout: '0.00:15:00', retry: 2, retryIntervalInSeconds: 120 }
          typeProperties: {
            source: {
              type: 'AzureDataExplorerSource'
              query: job.query
              queryTimeout: '00:10:00'
            }
            dataset: {
              referenceName: dataExplorerConnection
              type: 'DatasetReference'
              parameters: { database: databaseName, table: 'unused' }
            }
            firstRowOnly: false
          }
        }
        getWebhook('Get Webhook', job.channel, [], configDataset, webhookFile, keyVaultUri, secretName)
        {
          name: 'Check Webhook' // also when there's nothing to post, so a missing URL shows up before the first alert
          type: 'IfCondition'
          dependsOn: [{ activity: 'Get Webhook', dependencyConditions: ['Succeeded'] }]
          typeProperties: {
            expression: { type: 'Expression', value: '@startsWith(string(coalesce(${webhookUrl('Get Webhook', job.channel, keyVaultUri)}, \'\')), \'https://\')' }
            ifFalseActivities: [
              {
                name: 'No Webhook'
                type: 'Fail'
                typeProperties: { message: 'No webhook URL is stored for the channel ${job.channel}.', errorCode: 'NoWebhook' }
              }
            ]
          }
        }
        {
          name: 'For Each Message'
          type: 'ForEach'
          dependsOn: [
            { activity: 'Run Query', dependencyConditions: ['Succeeded'] }
            { activity: 'Check Webhook', dependencyConditions: ['Succeeded'] }
          ]
          typeProperties: {
            isSequential: true
            items: { type: 'Expression', value: '@activity(\'Run Query\').output.value' }
            activities: [
              {
                name: 'Post Message'
                type: 'WebActivity'
                policy: { timeout: '0.00:02:00', retry: 2, retryIntervalInSeconds: 60, secureInput: true } // the URL is the secret
                typeProperties: {
                  method: 'POST'
                  url: { type: 'Expression', value: '@${webhookUrl('Get Webhook', job.channel, keyVaultUri)}' }
                  headers: { 'Content-Type': 'application/json' }
                  body: { type: 'Expression', value: '@item().Message' }
                  turnOffAsync: true // Teams answers 202; don't wait for a status URL
                }
              }
            ]
          }
        }
        {
          name: 'Post Failure Notice' // otherwise a stopped cluster looks the same as "no alerts"
          type: 'WebActivity'
          dependsOn: [
            { activity: 'Run Query', dependencyConditions: ['Failed'] }
            { activity: 'Check Webhook', dependencyConditions: ['Succeeded'] }
          ]
          policy: { timeout: '0.00:02:00', retry: 2, retryIntervalInSeconds: 60, secureInput: true }
          typeProperties: {
            method: 'POST'
            url: { type: 'Expression', value: '@${webhookUrl('Get Webhook', job.channel, keyVaultUri)}' }
            headers: { 'Content-Type': 'application/json' }
            body: notice('Could not check: ${job.title}', 'The cost query failed, so this check was skipped. Is the Data Explorer cluster running? Details: Data Factory, Monitor, ${job.pipeline}.')
            turnOffAsync: true
          }
        }
      ], job.reportToAll ? [
        // the team's webhook is missing or refused the message: tell the all-costs channel
        getWebhook('Get All-Costs Webhook', 'all', [
          { activity: 'Run Query', dependencyConditions: ['Succeeded'] }
          { activity: 'For Each Message', dependencyConditions: ['Failed', 'Skipped'] }
        ], configDataset, webhookFile, keyVaultUri, secretName)
        {
          name: 'Post Delivery Notice'
          type: 'WebActivity'
          dependsOn: [{ activity: 'Get All-Costs Webhook', dependencyConditions: ['Succeeded'] }]
          policy: { timeout: '0.00:02:00', retry: 2, retryIntervalInSeconds: 60, secureInput: true }
          typeProperties: {
            method: 'POST'
            url: { type: 'Expression', value: '@${webhookUrl('Get All-Costs Webhook', 'all', keyVaultUri)}' }
            headers: { 'Content-Type': 'application/json' }
            body: notice('Could not deliver: ${job.title}', 'The team\'s channel did not get this message. Is its webhook URL stored, and does its Teams workflow still exist? Details: Data Factory, Monitor, ${job.pipeline}.')
            turnOffAsync: true
          }
        }
        {
          name: 'Mark Run Failed' // the notice succeeded, the run didn't
          type: 'Fail'
          dependsOn: [{ activity: 'Post Delivery Notice', dependencyConditions: ['Succeeded'] }]
          typeProperties: { message: 'The message was not delivered to the team\'s channel.', errorCode: 'NotDelivered' }
        }
      ] : [])
    }
  }
]

resource triggers 'Microsoft.DataFactory/factories/triggers@2018-06-01' = [
  for schedule in schedules: {
    parent: dataFactory
    name: 'notifications_${schedule}'
    dependsOn: [pipelines]
    properties: {
      type: 'ScheduleTrigger'
      pipelines: map(filter(jobs, j => j.schedule == schedule), j => {
        pipelineReference: { type: 'PipelineReference', referenceName: j.pipeline }
      })
      typeProperties: {
        recurrence: {
          frequency: schedule == 'daily' ? 'Day' : 'Week'
          interval: 1
          startTime: timeZone == 'UTC' ? '2026-01-01T00:00:00Z' : '2026-01-01T00:00:00'
          timeZone: timeZone
          schedule: union({ hours: [hour], minutes: [0] }, schedule == 'daily' ? {} : { weekDays: ['Tuesday'] })
        }
      }
    }
  }
]

output pipelineNames array = [for job in jobs: job.pipeline]
