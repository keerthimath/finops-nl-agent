// Runs the alert rules and the weekly digest from the FinOps hub's own Data Factory and posts them to a Teams channel.
//
//   python pipeline/build.py        // after changing rules/
//   az deployment group create -g <hub resource group> -f pipeline/main.bicep -p dataFactoryName=<hub data factory> webhookUrl="$(pbpaste)"
//
// webhookUrl (copied from the Teams workflow; pbpaste reads the macOS clipboard) goes to Key Vault only. Leave it out to
// keep the stored one. Never put it in a file in this repo: anyone who has it can post to the channel.
//
// Adds to the hub, changes nothing in it: one pipeline per rule, two triggers, and a Key Vault for the webhook URL.
// The triggers are created STOPPED. Start them yourself, and stop them before redeploying (Azure can't update a running
// trigger). Redeploying the FinOps hub itself starts every trigger in its Data Factory, including these.
// Uses the hub's existing Data Explorer connection, so the cluster must be running when a trigger fires.
// Needs Owner or User Access Administrator on the resource group (it lets Data Factory read the one secret).
// Hubs with private networking: not supported yet (the web calls run on the public integration runtime).

@description('Required. The FinOps hub\'s Data Factory, in this resource group.')
param dataFactoryName string

@description('Optional. The hub\'s Data Explorer linked service and dataset (same name) and database.')
param dataExplorerConnection string = 'hubDataExplorer'
param databaseName string = 'Hub'

@description('Optional. Name of the new Key Vault that holds the webhook URL.')
@maxLength(24)
param keyVaultName string = 'finopsmsg${uniqueString(resourceGroup().id, dataFactoryName)}'

@description('Optional. Name of the secret that holds the webhook URL.')
param secretName string = 'notifications-webhook'

@description('Optional. The Teams workflow\'s webhook URL. Leave empty to keep the one already stored.')
@secure()
param webhookUrl string = ''

@description('Optional. Dashboard to link to from every message.')
param dashboardLink string = ''

@description('Optional. Windows time zone name for the schedule, e.g. Eastern Standard Time.')
param timeZone string = 'UTC'

@description('Optional. Hour of the day to send at. The digest goes out on Tuesdays, so it covers Monday to Sunday.')
@minValue(0)
@maxValue(23)
param hour int = 8

param location string = resourceGroup().location

var rules = loadJsonContent('rules.json')
var schedules = ['daily', 'weekly']

resource dataFactory 'Microsoft.DataFactory/factories@2018-06-01' existing = {
  name: dataFactoryName
}

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: keyVaultName
  location: location
  properties: {
    tenantId: tenant().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
  }
}

resource webhook 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = if (!empty(webhookUrl)) {
  parent: vault
  name: secretName
  properties: { value: webhookUrl }
}

// Key Vault Secrets User
resource readSecret 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, dataFactory.id, 'secrets-user')
  scope: vault
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
    principalId: dataFactory.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

resource pipelines 'Microsoft.DataFactory/factories/pipelines@2018-06-01' = [
  for rule in rules: {
    parent: dataFactory
    name: 'notifications_${rule.id}'
    properties: {
      description: rule.title
      concurrency: 1
      folder: { name: 'notifications' }
      activities: [
        {
          name: 'Run Query'
          description: 'One row per message, no rows when there is nothing to report.'
          type: 'Lookup'
          policy: { timeout: '0.00:15:00', retry: 2, retryIntervalInSeconds: 120 }
          typeProperties: {
            source: {
              type: 'AzureDataExplorerSource'
              query: replace(rule.query, '__DASHBOARD_LINK__', replace(replace(dashboardLink, '\\', '%5C'), '\'', '%27'))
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
        {
          name: 'Get Webhook'
          type: 'WebActivity'
          policy: { timeout: '0.00:05:00', retry: 2, retryIntervalInSeconds: 30, secureOutput: true }
          typeProperties: {
            method: 'GET'
            url: '${vault.properties.vaultUri}secrets/${secretName}?api-version=7.4'
            authentication: { type: 'MSI', resource: 'https://${substring(environment().suffixes.keyvaultDns, 1)}' }
          }
        }
        {
          name: 'For Each Message'
          type: 'ForEach'
          dependsOn: [
            { activity: 'Run Query', dependencyConditions: ['Succeeded'] }
            { activity: 'Get Webhook', dependencyConditions: ['Succeeded'] }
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
                  url: { type: 'Expression', value: '@activity(\'Get Webhook\').output.value' }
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
            { activity: 'Get Webhook', dependencyConditions: ['Succeeded'] }
          ]
          policy: { timeout: '0.00:02:00', retry: 2, retryIntervalInSeconds: 60, secureInput: true }
          typeProperties: {
            method: 'POST'
            url: { type: 'Expression', value: '@activity(\'Get Webhook\').output.value' }
            headers: { 'Content-Type': 'application/json' }
            body: string({
              type: 'message'
              attachments: [
                {
                  contentType: 'application/vnd.microsoft.card.adaptive'
                  content: {
                    type: 'AdaptiveCard'
                    '$schema': 'http://adaptivecards.io/schemas/adaptive-card.json'
                    version: '1.5'
                    body: [
                      { type: 'TextBlock', wrap: true, weight: 'Bolder', color: 'Warning', text: 'Could not check: ${rule.title}' }
                      { type: 'TextBlock', wrap: true, text: 'The cost query failed, so this check was skipped. Is the Data Explorer cluster running? Details: Data Factory, Monitor, notifications_${rule.id}.' }
                    ]
                  }
                }
              ]
            })
            turnOffAsync: true
          }
        }
      ]
    }
  }
]

resource triggers 'Microsoft.DataFactory/factories/triggers@2018-06-01' = [
  for schedule in schedules: {
    parent: dataFactory
    name: 'notifications_${schedule}'
    dependsOn: [pipelines, readSecret]
    properties: {
      type: 'ScheduleTrigger'
      pipelines: map(filter(rules, r => r.schedule == schedule), r => {
        pipelineReference: { type: 'PipelineReference', referenceName: 'notifications_${r.id}' }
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

output keyVaultName string = vault.name
output pipelineNames array = [for rule in rules: 'notifications_${rule.id}']
