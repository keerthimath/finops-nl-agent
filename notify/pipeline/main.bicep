// One Data Factory pipeline that posts cost alerts (daily) and a cost digest (weekly) from a FinOps hub to Teams channels.
//
//   python pipeline/build.py        // after changing rules/
//   az deployment group create -g <hub resource group> -f pipeline/main.bicep -p dataFactoryName=<hub data factory>
//
// Channels, their teams' scopes and their webhook URLs are not in this template. The pipeline reads them on every run from
// notifications.json in the hub storage account's config container, so adding a team needs no deployment:
//
//   {
//     "channels": [
//       { "id": "all", "name": "", "allCosts": true, "saveReport": false },
//       { "id": "team-a", "name": "Team A", "allCosts": false, "scopeColumn": "SubAccountId", "scopes": ["/subscriptions/<id>"], "saveReport": false }
//     ],
//     "webhooks": { "all": "https://...", "team-a": "https://..." }
//   }
//
// Or one Teams workflow for every team: give the team a "destination" (teamId, channelId, and site and folder for the report) and
// no webhook. Its messages then go to the all channel's webhook with the destination added, and the workflow delivers them there.
// See teams-workflow.md.
//
// Whoever can change that file decides who sees which costs. Row-level security (RLS) can't do this filtering: Data Factory runs
// every query, and with RLS on it must be in allow_all. Webhook URLs are secrets; they can be in a Key Vault instead (keyVaultUri).
//
// Adds to the hub, changes nothing in it: one pipeline and two triggers. No new resources or permissions.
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

@description('Optional. File in the config container with the channels. Don\'t end it in settings.json: the hub reacts to those.')
param channelsFile string = 'notifications.json'

@description('Optional. Read the webhook URLs from this existing Key Vault instead, e.g. https://<name>.vault.azure.net/. Data Factory needs Key Vault Secrets User on it.')
param keyVaultUri string = ''

@description('Optional. With keyVaultUri: name of the secret for the all channel. Team channels add -<channel id>.')
param secretName string = 'notifications-webhook'

@description('Optional. Dashboard to link to from every message.')
param dashboardLink string = ''

@description('Optional. How many channels to query at the same time. Lower it if the cluster is small or busy.')
@minValue(1)
@maxValue(20)
param parallelChannels int = 4

@description('Optional. Windows time zone name for the schedule, e.g. Eastern Standard Time.')
param timeZone string = 'UTC'

@description('Optional. Hour of the day to send at. The digest goes out on Tuesdays, so it covers Monday to Sunday.')
@minValue(0)
@maxValue(23)
param hour int = 8

var queries = loadJsonContent('queries.json')
var schedules = ['daily', 'weekly']
var link = replace(replace(dashboardLink, '\\', '%5C'), '\'', '%27')
var useVault = !empty(keyVaultUri)
var vaultSecrets = '${endsWith(keyVaultUri, '/') ? keyVaultUri : '${keyVaultUri}/'}secrets/${secretName}'

// Data Factory expressions
var config = 'activity(\'Get Channels\').output?.firstRow'
var allWebhook = useVault ? 'activity(\'Get All-Costs Secret\').output?.value' : '${config}?.webhooks?.all'
var hasDestination = 'not(equals(item()?.destination, null))'
var webhook = useVault ? 'activity(\'Get Secret\').output?.value' : 'if(${hasDestination}, ${allWebhook}, ${config}?.webhooks?[item().id])'
// Complete, or the shared workflow would use its own channel and folder instead. The all channel is that own channel, so it has none.
var destinationComplete = 'or(not(${hasDestination}), and(and(not(equals(item().id, \'all\')), and(not(empty(item()?.destination?.teamId)), not(empty(item()?.destination?.channelId)))), or(not(equals(item()?.saveReport, true)), and(not(empty(item()?.destination?.site)), not(empty(item()?.destination?.folder))))))'
// name, allCosts, scopeColumn, scopes, saveReport, date: see rules/lib/channel.kql. JSON, so a name can't change the query.
var channelValues = 'string(createArray(item()?.name, item()?.allCosts, item()?.scopeColumn, item()?.scopes, item()?.saveReport, pipeline().parameters.date))'

// A message (JSON text, without the @) with the channel's destination added to it, if it has one
func addressed(message string) string => 'if(equals(item()?.destination, null), ${message}, concat(substring(${message}, 0, sub(length(${message}), 1)), \',"destination":\', string(item()?.destination), \'}\'))'

// A short Teams message without costs. __ID__ becomes the channel's id.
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
func post(name string, dependsOn array, urlExpression string, body object) object => {
  name: name
  type: 'WebActivity'
  dependsOn: dependsOn
  policy: { timeout: '0.00:02:00', retry: 2, retryIntervalInSeconds: 60, secureInput: true } // the URL is the secret
  typeProperties: {
    method: 'POST'
    url: { type: 'Expression', value: '@${urlExpression}' }
    headers: { 'Content-Type': 'application/json' }
    body: body
    turnOffAsync: true // Teams answers 202; don't wait for a status URL
  }
}
func noticeText(text string) string => 'replace(replace(\'${replace(text, '\'', '\'\'')}\', \'__ID__\', replace(replace(string(item().id), \'"\', \'\'), \'\\\', \'\')), \'__SCHEDULE__\', pipeline().parameters.schedule)'
func getSecret(name string, dependsOn array, url object) object => {
  name: name
  type: 'WebActivity'
  dependsOn: dependsOn
  policy: { timeout: '0.00:05:00', retry: 2, retryIntervalInSeconds: 30, secureOutput: true }
  typeProperties: {
    method: 'GET'
    url: url
    authentication: { type: 'MSI', resource: 'https://${substring(environment().suffixes.keyvaultDns, 1)}' }
  }
}
func fail(name string, dependsOn array, message string, code string) object => {
  name: name
  type: 'Fail'
  dependsOn: dependsOn
  typeProperties: { message: { type: 'Expression', value: message }, errorCode: code }
}
func on(activity string, conditions string[]) object => { activity: activity, dependencyConditions: conditions }

resource dataFactory 'Microsoft.DataFactory/factories@2018-06-01' existing = {
  name: dataFactoryName
}

// for one channel; the channels are independent, so a problem with one doesn't stop the others
var perChannel = concat(useVault ? [
  getSecret('Get Secret', [], {
    type: 'Expression'
    value: '@concat(\'${vaultSecrets}\', if(or(equals(item().id, \'all\'), ${hasDestination}), \'\', concat(\'-\', item().id)), \'?api-version=7.4\')'
  })
] : [], [
  {
    name: 'Check Channel' // before the query, so a mistake in the file shows up before the first alert
    type: 'IfCondition'
    dependsOn: useVault ? [on('Get Secret', ['Succeeded'])] : []
    typeProperties: {
      expression: {
        type: 'Expression'
        value: '@and(and(startsWith(string(coalesce(${webhook}, \'\')), \'https://\'), ${destinationComplete}), or(equals(item()?.allCosts, true), and(contains(createArray(\'SubAccountId\', \'x_ResourceGroupName\'), coalesce(item()?.scopeColumn, \'\')), not(empty(item()?.scopes)))))'
      }
      ifFalseActivities: [
        fail('Incomplete Channel', [], '@concat(\'The channel \', item().id, \' has no webhook URL, an incomplete destination, or no scopeColumn and scopes.\')', 'IncompleteChannel')
      ]
    }
  }
  {
    name: 'Run Query'
    description: 'The channel\'s message, or no row when there is nothing to report.'
    type: 'Lookup'
    dependsOn: [on('Check Channel', ['Succeeded'])]
    policy: { timeout: '0.00:15:00', retry: 2, retryIntervalInSeconds: 60 }
    typeProperties: {
      source: {
        type: 'AzureDataExplorerSource'
        query: {
          type: 'Expression'
          value: '@replace(if(equals(pipeline().parameters.schedule, \'weekly\'), variables(\'weekly\'), variables(\'daily\')), \'__CHANNEL__\', ${channelValues})'
        }
        queryTimeout: '00:10:00'
      }
      dataset: {
        referenceName: dataExplorerConnection
        type: 'DatasetReference'
        parameters: { database: databaseName, table: 'unused' }
      }
      firstRowOnly: true
    }
  }
  {
    name: 'Send Message'
    type: 'IfCondition'
    dependsOn: [on('Run Query', ['Succeeded'])]
    typeProperties: {
      expression: { type: 'Expression', value: '@not(empty(activity(\'Run Query\').output?.firstRow?.Message))' }
      ifTrueActivities: [
        post('Post Message', [], webhook, { type: 'Expression', value: '@${addressed('activity(\'Run Query\').output.firstRow.Message')}' })
      ]
    }
  }
  post('Post Not Checked', [on('Run Query', ['Failed'])], webhook, {
    type: 'Expression'
    value: '@${addressed(noticeText(notice('Could not check: __SCHEDULE__ costs', 'The cost query failed, so this check was skipped. Details: Data Factory, Monitor, notifications.')))}'
  })
  fail('Not Checked', [on('Post Not Checked', ['Succeeded', 'Failed'])], '@concat(\'The query failed for the channel \', item().id, \'.\')', 'NotChecked') // the notice may have succeeded, the run didn't
  post('Post Not Delivered', [
    on('Run Query', ['Succeeded', 'Skipped'])
    on('Send Message', ['Failed', 'Skipped'])
  ], allWebhook, {
    type: 'Expression'
    value: '@${noticeText(notice('Could not deliver: __SCHEDULE__ costs for __ID__', 'This channel did not get its message. Is it complete in notifications.json, with the right webhook URL or destination, and does its Teams workflow still exist? Details: Data Factory, Monitor, notifications.'))}'
  })
  fail('Not Delivered', [on('Post Not Delivered', ['Succeeded', 'Failed'])], '@concat(\'The message was not delivered to the channel \', item().id, \'.\')', 'NotDelivered')
])

resource pipeline 'Microsoft.DataFactory/factories/pipelines@2018-06-01' = {
  parent: dataFactory
  name: 'notifications'
  properties: {
    description: 'Cost alerts (schedule = daily) or the cost digest (schedule = weekly) for every channel in ${channelsFile}.'
    concurrency: 1
    folder: { name: 'notifications' }
    parameters: {
      schedule: { type: 'string', defaultValue: 'daily' } // daily or weekly
      channel: { type: 'string', defaultValue: '' } // one channel's id; empty = all of them
      date: { type: 'string', defaultValue: '' } // last day to look at, e.g. 2026-10-15; empty = two days ago
    }
    variables: {
      // not in an expression: those are limited to 8,192 characters
      daily: { type: 'String', defaultValue: replace(queries.daily, '__DASHBOARD_LINK__', link) }
      weekly: { type: 'String', defaultValue: replace(queries.weekly, '__DASHBOARD_LINK__', link) }
    }
    activities: concat([
      {
        name: 'Get Channels'
        type: 'Lookup'
        policy: { timeout: '0.00:05:00', retry: 2, retryIntervalInSeconds: 30, secureOutput: true } // has the webhook URLs
        typeProperties: {
          source: {
            type: 'JsonSource'
            storeSettings: { type: 'AzureBlobFSReadSettings', recursive: false }
            formatSettings: { type: 'JsonReadSettings' }
          }
          dataset: { referenceName: configDataset, type: 'DatasetReference', parameters: { fileName: channelsFile } }
          firstRowOnly: true
        }
      }
      {
        name: 'Choose Channels'
        type: 'Filter'
        dependsOn: [on('Get Channels', ['Succeeded'])]
        typeProperties: {
          items: { type: 'Expression', value: '@${config}.channels' } // without the URLs: this shows in the run history
          condition: { type: 'Expression', value: '@or(empty(pipeline().parameters.channel), equals(item().id, pipeline().parameters.channel))' }
        }
      }
      {
        name: 'Check Parameters'
        type: 'IfCondition'
        dependsOn: [on('Choose Channels', ['Succeeded'])]
        typeProperties: {
          expression: {
            type: 'Expression'
            value: '@and(contains(createArray(\'daily\', \'weekly\'), pipeline().parameters.schedule), greater(activity(\'Choose Channels\').output.filteredItemsCount, 0))'
          }
          ifFalseActivities: [
            fail('Nothing To Do', [], '@concat(\'No channel \', pipeline().parameters.channel, \' in ${channelsFile}, or the schedule is not daily or weekly.\')', 'NothingToDo')
          ]
        }
      }
      {
        name: 'Check Hub' // once, so a stopped cluster gives one notice and not one per channel
        type: 'Lookup'
        dependsOn: [on('Check Parameters', ['Succeeded'])]
        policy: { timeout: '0.00:05:00', retry: 2, retryIntervalInSeconds: 120 }
        typeProperties: {
          source: { type: 'AzureDataExplorerSource', query: 'Costs_v1_2() | take 1 | project Ready = 1', queryTimeout: '00:02:00' }
          dataset: {
            referenceName: dataExplorerConnection
            type: 'DatasetReference'
            parameters: { database: databaseName, table: 'unused' }
          }
          firstRowOnly: true
        }
      }
      {
        name: 'For Each Channel'
        type: 'ForEach'
        dependsOn: concat([on('Check Hub', ['Succeeded'])], useVault ? [on('Get All-Costs Secret', ['Completed'])] : [])
        typeProperties: {
          isSequential: false
          batchCount: parallelChannels
          items: { type: 'Expression', value: '@activity(\'Choose Channels\').output.value' }
          activities: perChannel
        }
      }
      post('Post Hub Notice', concat([on('Check Hub', ['Failed'])], useVault ? [on('Get All-Costs Secret', ['Succeeded'])] : []), allWebhook, {
        type: 'Expression'
        value: '@replace(\'${notice('Could not check: __SCHEDULE__ costs', 'The cost query failed, so no channel was checked. Is the Data Explorer cluster running? Details: Data Factory, Monitor, notifications.')}\', \'__SCHEDULE__\', pipeline().parameters.schedule)'
      })
      fail('No Hub', [on('Post Hub Notice', ['Succeeded', 'Failed'])], 'The hub could not be queried.', 'NoHub')
    ], useVault ? [
      getSecret('Get All-Costs Secret', [on('Check Parameters', ['Succeeded'])], { type: 'Expression', value: '${vaultSecrets}?api-version=7.4' })
    ] : [])
  }
}

resource triggers 'Microsoft.DataFactory/factories/triggers@2018-06-01' = [
  for schedule in schedules: {
    parent: dataFactory
    name: 'notifications_${schedule}'
    properties: {
      type: 'ScheduleTrigger'
      pipelines: [
        {
          pipelineReference: { type: 'PipelineReference', referenceName: pipeline.name }
          parameters: { schedule: schedule }
        }
      ]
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

output pipelineName string = pipeline.name
