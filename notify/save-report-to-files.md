# Save the weekly report to the channel's Files

Changes the Teams workflow you already have. Same URL, nothing new in Azure. About 10 minutes, once per channel.

## 1. Open the workflow

Go to make.powerautomate.com with your work account, then **My flows**, the `demo-team-a` workflow, **Edit**.

It has a trigger ("When a Teams webhook request is received") and a loop that posts each card. Leave both as they are.

## 2. Check whether the message has a report

Below the loop (not inside it), add **Condition**:

- Left (as an expression): `empty(triggerBody()?['report'])`
- **is equal to**
- Right (as an expression): `false`

Daily alerts have no report, so they stop here.

## 3. Under "True", save the file

**Try PDF first.** Add these four actions in order:

1. **OneDrive for Business: Create file**
   - Folder path: `/`
   - File name: `triggerBody()?['report']?['name']`
   - File content: `triggerBody()?['report']?['html']`
2. **OneDrive for Business: Convert file**
   - File: the **Id** from step 1
   - Target type: `PDF`
3. **SharePoint: Create file**
   - Site address: the Team's site
   - Folder path: use the folder button: **Shared Documents** (or **Documents**), then the channel's folder
   - File name: `replace(triggerBody()?['report']?['name'], '.html', '.pdf')`
   - File content: the **File content** from step 2
4. **OneDrive for Business: Delete file**
   - File: the **Id** from step 1

Enter the `triggerBody()` values as expressions (the **fx** button), not as text.

**If the PDF comes out badly:** remove 1, 2 and 4, and in 3 use `triggerBody()?['report']?['name']` and `triggerBody()?['report']?['html']`.
People then download the file and open it in a browser.

**Private or shared channel:** it has its own SharePoint site. Pick that site in 3, not the Team's.

## 4. Save

Don't run it by hand: it needs a message. A test message with made-up data comes next.
