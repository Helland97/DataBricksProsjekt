# Claude mot gold via Databricks MCP (steg 6)

Claude Code spør gold-laget gjennom Databricks' innebygde (managed) MCP-servere, som tjenestekontoen
`sp-mcp-reader`. Den kan lese `lakehouse_dev.gold` og ingenting annet. Bakgrunn og risikoer: `STEG6-PLAN.md`.

| Fil | Hva |
|---|---|
| `.mcp.json` | De to MCP-serverne (`dbx-genie`, `dbx-sql`). URL og token kommer fra miljøvariabler, ingenting hemmelig i filen |
| `.claude/settings.json` | Begrensninger for dataøkten: `execute_sql` (kan skrive) er nektet, det samme er nett, shell, sub-agenter, claude.ai-koblingene (Gmail, Drive, ...) og lesing av `.env` |
| `get-token.ps1` | Henter et OAuth-token for leseren (1 time, scope `sql genie`) til `$env:DBX_MCP_TOKEN` |
| `.env` / `.env.example` | Klient-id og secret for leseren. `.env` er gitignored |
| `genie-space.json` / `deploy_genie.py` / `genie-space.id` | Genie-rommet som kode: tabeller, instruksjoner, eksempelspørringer og benchmarks. Scriptet oppretter eller oppdaterer rommet og deler det med leseren |
| `check_reader.py` | Beviser at leseren bare kan lese gold. Kjør etter hver endring i tilganger |
| `questions.md` | Ti spørsmål med fasit, og resultatene |

## Starte en dataøkt

```powershell
cd mcp
. ./get-token.ps1      # setter DBX_MCP_TOKEN, DATABRICKS_HOST og GENIE_SPACE_ID i dette skallet
claude                 # start fra mcp/, så .mcp.json og .claude/settings.json gjelder
```

- Første gang spør Claude Code om du stoler på MCP-serverne i `.mcp.json`. Svar ja for `dbx-genie` og `dbx-sql`.
- `/mcp` i Claude Code viser om de er koblet til.
- Etter en time utløper tokenet (401). Avslutt, kjør `. ./get-token.ps1` på nytt og start `claude` igjen.
- Ikke slå på auto-godkjenning i denne økten. Hvert verktøykall viser SQL-en før den kjøres. Det er kontrollen.
- Ikke start dataøkten fra repo-roten. Da gjelder ikke begrensningene i `mcp/.claude/settings.json`.

## Vedlikehold

```powershell
uv run --no-project python mcp/check_reader.py   # alle linjer PASS
uv run --no-project python mcp/deploy_genie.py   # etter endring i genie-space.json
```

Secreten utløper 2027-01-07. Ny secret: workspace → *Settings → Identity and access → Service principals →
sp-mcp-reader → Secrets → Generate secret*, og lim den inn i `mcp/.env`. Slett den gamle.
