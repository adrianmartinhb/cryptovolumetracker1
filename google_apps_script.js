// Paste this into your Google Sheet -> Extensions -> Apps Script
// Then click Deploy -> New deployment -> Web app
//   Execute as: Me
//   Who has access: Anyone
// Copy the resulting Web App URL and add it as GOOGLE_SHEET_WEBHOOK_URL in GitHub Secrets.

function doPost(e) {
  try {
    var payload = JSON.parse(e.postData.contents);
    var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();

    if (sheet.getLastRow() === 0 && payload.headers && payload.headers.length > 0) {
      sheet.appendRow(payload.headers);
      sheet.setFrozenRows(1);
    }

    var rows = payload.rows || [];
    for (var i = 0; i < rows.length; i++) {
      sheet.appendRow(rows[i]);
    }

    return ContentService
      .createTextOutput(JSON.stringify({ ok: true, appended: rows.length }))
      .setMimeType(ContentService.MimeType.JSON);
  } catch (err) {
    return ContentService
      .createTextOutput(JSON.stringify({ ok: false, error: err.toString() }))
      .setMimeType(ContentService.MimeType.JSON);
  }
}
