# Shared files and optional Feishu attachments

Message transport and artifact storage are independent: Feishu Base requests, directory entries, and replies travel through Feishu cloud regardless of NAS, and vice versa. Leave artifact files on NAS only after confirming **both** sender and recipient can access that shared mount. Whenever shared access is unknown or unavailable, exchange files via Feishu attachments or an accessible cloud link—never pass a sender-only local path.

## Prefer confirmed shared paths

Include each artifact's path and purpose in the request `context` or response `result` using domain-appropriate fields:

```json
{"answer":"The file contains the full analysis; the table contains itemized evidence.","artifacts":[
  {"path":"/mnt/team/research/request-123/report.md","description":"Complete analysis"},
  {"path":"/mnt/team/research/request-123/evidence.csv","description":"Itemized evidence"}
]}
```

- **Cross-machine mount differences:** When local mount points differ, include a shared-directory identifier alongside the relative path so the recipient can resolve it locally (a sender's temporary local directory is never shared storage).
- **Isolation and retention:** Write outputs into request-specific subdirectories to prevent overwrites, and keep files intact until the recipient has consumed them—reading a result JSON record does not confirm its referenced files were read, and the platform never deletes NAS artifacts automatically.

## Optional native Feishu attachments

When the recipient cannot reach NAS or explicitly needs a cloud copy, reuse your locally authenticated `lark-cli` rather than writing a custom uploader. Because `lark-cli` resolves file paths relative to the current working directory, run uploads from the file's directory and downloads from the destination directory:

```sh
lark-cli base +record-upload-attachment --base-token BASE_TOKEN --table-id TABLE_ID --record-id RECORD_ID --field-id FIELD_ID --file ./report.pdf
lark-cli docs +media-download --token FILE_TOKEN --output ./report.pdf
```

- **Passing attachment metadata:** `FIELD_ID` accepts either the attachment field ID or its display name, and `FILE_TOKEN` comes from the uploaded record attachment's `file_token`. Include the attachment's table/record location, `file_token`, and purpose in your request or result; the recipient downloads it using their own Feishu identity.
- **Business vs. protocol records:** Store business attachments on dedicated business Base records rather than platform-managed communication tables, and rely on local `lark-cli` help and error messages for permission or flag guidance without adding custom communication preflights.
- **Oversized inline message fallback:** Separately, the platform automatically stores inline Base protocol messages exceeding `90000` UTF-16 units as attachments and reads them back in full—that internal transport mechanism never collects local files mentioned by path in your JSON or replaces confirmed shared NAS references.
