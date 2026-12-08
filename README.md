# DataBricksProsjekt

Hands-on lakehouse-prosjekt på Azure Databricks: Terraform-infrastruktur, ingest med dlt til bronze,
modellering med dbt core (silver/gold), Unity Catalog-tilgangsstyring, orkestrering med Databricks
Workflows og CI/CD i GitHub Actions.

All kode ligger i dette repoet. Databricks kobles til repoet (Git folder / Git-kilde i jobber), så koden
hentes herfra og kopieres ikke inn manuelt.

## Struktur

| Mappe            | Innhold                                                                 |
|------------------|-------------------------------------------------------------------------|
| `infra/`         | Terraform (azurerm + databricks provider): RG, ADLS Gen2, workspace, UC  |
| `ingestion/`     | Syntetiske data (Faker), fake kilde og dlt-pipelines til bronze          |
| `dbt/`           | dbt core-prosjekt: silver og gold, snapshots, tester, docs               |
| `orchestration/` | Databricks Workflows/Jobs-definisjoner (og ev. lokal Airflow som bonus)  |
| `ci/`            | Hjelpeskript for CI. Selve GitHub Actions-workflows ligger i `.github/workflows/` |
| `dashboards/`    | AI/BI-dashboard på gold (`.lvdash.json`), deployet med Terraform (`dashboard.tf`) |
| `mcp/`           | Claude mot gold via Databricks MCP: token-skript, Genie-rom som kode, tilgangssjekk, spørsmålsliste |

## Tilgangsstyring: roller

> **Status: planlagt, ikke implementert.** Steg 4 ble blokkert av begrensninger i Azure (se
> [Kjente begrensninger](#kjente-begrensninger)). Seksjonen beskriver designet slik det er planlagt i
> `STEG4-PLAN.md`. Gruppene, `sp-dbt` og `sp-test-*` finnes ikke ennå.

Tilgang gis til **grupper**, aldri til enkeltpersoner. Hver rolle er en gruppe på kontonivå i Databricks
(account group), definert i Terraform i `infra/02-databricks/`. Hva hver gruppe faktisk får lese og skrive,
står i grant-matrisen (steg 4, seksjon 3). Denne seksjonen beskriver *hvem* som finnes og *hvorfor*.

### Rollene

| Gruppe | Hvem | Trenger | Skal ikke |
|---|---|---|---|
| `dbx_pipeline` | Tjenestekontoen `sp-dbt` som jobben kjører som, og utvikleren som kjører dbt lokalt | Skrive til bronze, silver, gold, audit og governance | Ha menneskelige medlemmer i prod |
| `dbx_engineers` | Dataingeniører | Lese alle lag for å feilsøke, og kjøre og følge med på jobber | Endre gold for hånd, eller se personopplysninger i klartekst |
| `dbx_analysts` | Controllere og analytikere | Lese gold for alle kunder | Se bronze og silver, eller se e-post og adresse |
| `dbx_auditors` | Revisor (intern eller ekstern) | Lese silver, gold, audit, historikk og lineage, med personopplysninger i klartekst | Endre noe som helst, noe sted |
| `kunde_<id>` | Én gruppe per kunde (demo: `kunde_10001`, `kunde_10002`) | Se sine egne rader i kundeportalen | Se andre kunders data eller interne tabeller |

**Hva «kunde» betyr her:** kundene i ERP-dataene (`customer_id` 10001, 10002, ...). Scenarioet er en
kundeportal der hver kunde kan logge inn og se sine egne fakturaer, åpne poster og sin egen oppsummering. Hvis
«kunde» i stedet betyr et revisjonsklient-selskap med eget ERP, er mekanismen den samme. Bare nøkkelen
filteret bruker endres, fra `customer_id` til for eksempel `company_id`.

### Prinsippene

1. **Grupper, ikke personer.** En person meldes inn i eller ut av en gruppe. Ingen grant nevner en bruker ved
   navn. Da blir «hvem har tilgang til X?» et spørsmål om gruppemedlemskap, og når noen slutter, fjernes de fra
   én gruppe i stedet for fra grants spredt over mange tabeller.
2. **Bare pipelinen skriver.** Mennesker leser. En endring i gold går via Git og jobben, aldri via en `UPDATE`
   i en notebook. Det er det som gjør tallene og Delta-historikken troverdige.
3. **Jobben kjører som en tjenestekonto (service principal), ikke som en person.** Kjører jobben som den som
   opprettet den, får den alle den personens rettigheter. Som `sp-dbt` kan den gjøre akkurat det
   `dbx_pipeline` kan, og historikken viser `sp-dbt` som den som skrev.
4. **Kontogrupper, ikke workspace-grupper.** Unity Catalog forstår bare grupper på kontonivå. Workspace-lokale
   grupper ser like ut i grensesnittet, men kan ikke brukes i grants. Row filters sjekker derfor
   `is_account_group_member()`, ikke `is_member()`.
5. **Standard er nei.** Uten grant er det ingen tilgang, og en gruppe som ikke er nevnt i et row filter, ser
   ingen rader. En gruppe man har glemt, ser altså for lite, ikke for mye.

### Kjente kompromisser (bare i dev)

- **Utvikleren er med i `dbx_pipeline`.** dbt kjøres også lokalt, og pipelinen må se ufiltrerte og umaskerte
  data for å bygge gold riktig. I prod er ingen mennesker med i denne gruppen. Der kjører bare jobben, som `sp-dbt`.
- **Test-tjenestekontoer.** Hver rolle har en `sp-test-*`-konto, slik at det kan testes automatisk at for
  eksempel en kunde ikke ser andre kunders data. Det kan ikke bevises når man er logget inn som seg selv, siden man
  da ser alt. Kontoenes hemmeligheter fjernes når testingen er ferdig.

## CI-identitet

GitHub Actions logger inn som Entra-appen **`gh-dbxprosjekt-ci`** med **OIDC** (federated credentials). GitHub
utsteder et kortlivet token per kjøring, og Entra stoler bare på tokens fra dette repoet. Det finnes **ingen
lagrede hemmeligheter**: appen har ingen client secret og intet sertifikat. Appen er laget for hånd med `az`
(`STEG5-PLAN.md`, seksjon 2.1), fordi Terraform-modulene selv trenger en identitet for å kjøre.

| Hvor | Rettighet | Hvorfor |
|---|---|---|
| Entra-appen | Federated credentials for `pull_request`, `main` og environment `ci` | Bare disse kjøringene i dette repoet kan logge inn som appen |
| `rg-dbxprosjekt-dev`, `rg-tfstate` | Reader | `terraform plan` må lese alle Azure-ressurser |
| Container `tfstate` | Storage Blob Data Contributor | `plan` tar en lås (lease) på state-filen. State-kontoen tillater bare Entra-innlogging |
| Databricks-workspacet | Contributor (bare på workspace-ressursen) | Gir workspace admin ved første innlogging, uten kontokonsollet |
| Unity Catalog | Grants i `infra/02-databricks/ci.tf` | Workspace admin gir ingen UC-rettigheter. `plan` må kunne lese alle UC-objekter, og dbt-bygg på PR-er leser bronze og lager egne `pr_<n>_*`-skjemaer |

**Unity Catalog-grants i `ci.tf`:**
- Storage credential og external location: `READ_FILES`. Det finnes ingen rettighet som bare gir lesetilgang
  til metadata, og `BROWSE` er ikke nok for en external location.
- Katalogen `lakehouse_dev`: `USE_CATALOG`, `BROWSE`, `CREATE_SCHEMA`.
- Alle skjemaer: `USE_SCHEMA`. Bare `bronze` får i tillegg `SELECT` og `READ_VOLUME`. CI leser aldri silver,
  gold eller audit i prod.

CI kan kjøre `terraform plan` og `dbt build`, men **aldri `terraform apply`**. Apply gjøres lokalt av utvikleren.

## Dashboard og Claude mot dataene

**Dashboardet** «Regnskap – oversikt» ligger i workspace-mappen `/Regnskap`. Det er et AI/BI-dashboard på gold med
to sider: kundefordringer og hovedbok. Begge sidene har en kontroll som skal vise 0: avviket mellom reskontro og
konto 1500, og summen av saldobalansen. Oppsettet ligger i `dashboards/regnskap.lvdash.json` og deployes med
`infra/02-databricks/dashboard.tf`. Endringer gjøres i UI-et, eksporteres og går via PR. Den som ser på
dashboardet, spør med **sine egne** tilganger (`embed_credentials = false`).

**Claude** spør gold gjennom Databricks' innebygde MCP-servere (Genie og Databricks SQL) som tjenestekontoen
**`sp-mcp-reader`**. Den er definert i `infra/02-databricks/reader.tf`. Slik starter du en økt: se `mcp/README.md`.

| Objekt | `sp-mcp-reader` | Hvorfor |
|---|---|---|
| Katalogen `lakehouse_dev` | `USE CATALOG` | For å nå et skjema. Ikke `BROWSE`: den trenger ikke vite at andre skjemaer finnes |
| Skjemaet `gold` | `USE SCHEMA`, `SELECT` | Oppgaven. På skjemanivå, så det overlever at dbt bygger tabellene på nytt |
| `bronze`, `silver`, `audit` | ingenting | Som analytikerrollen i steg 4 |
| Skriving (`MODIFY`, `CREATE`, `MANAGE`), eierskap | ingenting | Bare lesing. Håndheves av Unity Catalog, ikke av MCP-verktøyet eller prompten |
| SQL-warehouse | `CAN_USE` | Kjøre spørringer. Ikke endre eller stoppe warehouset |
| Genie-rommet | `CAN_RUN` | Stille spørsmål. Ikke endre instruksjonene |
| Workspace | ingen workspace-tilgang, ingen clustere | Den trenger bare SQL- og Genie-API-ene |

`mcp/check_reader.py` sjekker dette som leseren selv. Resultat 2026-12-08:

```text
PASS  SELECT gold.fct_invoices                  expected allowed  rows=[['165']]
PASS  SELECT silver.stg_erp__customers          expected denied   INSUFFICIENT_PERMISSIONS: ... USE SCHEMA on Schema 'lakehouse_dev.silver'
PASS  SELECT bronze.customers                   expected denied   INSUFFICIENT_PERMISSIONS: ... USE SCHEMA on Schema 'lakehouse_dev.bronze'
PASS  SELECT audit (any table)                  expected denied   PERMISSION_DENIED: ... BROWSE on Catalog 'lakehouse_dev'
PASS  CREATE TABLE in gold                      expected denied   PERMISSION_DENIED: ... CREATE TABLE on Schema 'lakehouse_dev.gold'
PASS  DELETE FROM gold (where false)            expected denied   PERMISSION_DENIED: ... MODIFY on Table 'lakehouse_dev.gold.rpt_trial_balance'
PASS  Edit Genie space (no-op, all-apis token)  expected denied   HTTP 403: You need "Can Edit" permission
PASS  Edit Genie space (no-op, MCP token)       expected denied   HTTP 403: You need "Can Edit" permission
PASS  Change warehouse ACL (no-op)              expected denied   HTTP 403: does not have Manage permissions
PASS  Ask Genie (Genie API)                     expected allowed  COMPLETED: SELECT `as_of_date`, SUM(`open_amount`) ...
PASS  MCP sql tools/list                        expected allowed  HTTP 200: ['execute_sql', 'execute_sql_read_only', 'poll_sql_result']
PASS  MCP genie tools/list                      expected allowed  HTTP 200: ['query_space_<id>', 'poll_response_<id>']
```

Merk at SQL-serverens `execute_sql` selv sier at den støtter `INSERT` og andre skrivinger. Det er derfor den er
nektet i `mcp/.claude/settings.json`, og derfor det som virkelig stopper skriving, er at leseren mangler `MODIFY`.

**Funn underveis: `/Shared` er ikke et trygt sted.** Den innebygde gruppen `users` har `CAN_MANAGE` på alt under
`/Shared`, og alle identiteter er med i `users`, også leseren. Første versjon av Genie-rommet lå der, og
`check_reader.py` viste at leseren kunne endre instruksjonene til rommet. Det betyr at den kunne styre hva Claude
får servert, selv uten å kunne skrive data. Dashboardet og Genie-rommet ligger derfor i `/Regnskap`, der bare
`admins` arver tilgang, og leseren får bare `CAN_RUN` eksplisitt.

**Revisjonsspor (Query History, filtrert på `sp-mcp-reader`), 2026-12-08:** 119 spørringer, hentet med
`/api/2.0/sql/history/queries`.

| Klient (`client_application`) | Fullført | Feilet | Hva |
|---|---:|---:|---|
| Databricks SQL Genie Space | 46 | 0 | Claude via Genie-MCP, og Genie-API-testen |
| Databricks SQL MCP | 40 | 3 | Claude via SQL-MCP. De 3 som feilet, er forsøkene mot silver |
| Python-urllib | 5 | 25 | `check_reader.py`. Alle 5 `DELETE` og 5 `CREATE` feilet med `PERMISSION_DENIED` |

Klientfeltet skiller Claude via Genie, Claude via SQL og skript. Men **via API-et kom teksten til alle spørringene
som `<REDACTED>`**, også for en workspace-admin, fordi spørringene tilhører en annen identitet. Da viser
revisjonssporet *at* leseren kjørte noe, og om det lyktes, men ikke *hva*. Hva Claude faktisk kjørte, finnes i
Claude-transkriptene (se `mcp/questions.md`). I prod bør begge deler arkiveres, eller `system.query.history`
brukes med riktige grants.

Resultatene fra de ti spørsmålene (20 Claude-kjøringer, alle riktige) står i `mcp/questions.md`.

**Risikoene, kort:**
- **Tilganger:** Claude er en bruker og får brukerens minste privilegium. Grants håndheves av Unity Catalog på
  serveren. Prompten, systemprompten og valget av MCP-verktøy er ikke sikkerhetskontroller. Tokenet varer i én
  time, og secreten ligger utenfor Terraform-state og Git.
- **Feil og hallusinerte spørringer:** Den typiske feilen er en gyldig spørring som svarer på et annet spørsmål
  (feil kundeversjon, feil periode, feil fortegn). Gold-modeller med testet logikk, kolonnebeskrivelser i UC,
  Genie-instruksjoner og eksempelspørringer reduserer feilen. At SQL-en vises før den kjøres, og spørsmål med kjent
  fasit (`mcp/questions.md`), fanger den. Et tall fra Claude er et spor, ikke et tall til en rapport.
- **Eksponering av data:** Alt en spørring returnerer, går til modellen. Gold har navn, adresser og e-post. I prod
  ville leseren bare fått et eget skjema med views uten personopplysninger. Dataøkten har ingen vei ut: nett,
  shell, sub-agenter og claude.ai-koblingene er nektet i `mcp/.claude/settings.json`. Det begrenser også
  prompt-injeksjon via data.

## Kjente begrensninger

| Begrensning | Årsak | Konsekvens | Planlagt løsning |
|---|---|---|---|
| Ingen kontogrupper eller service principals på kontonivå | Steg 4 ble blokkert av begrensninger i Azure: Databricks-kontokonsollet (account admin) var ikke tilgjengelig | Steg 4 (grupper, row filters, kolonnemasker) er ikke implementert | Implementere steg 4 når tilgangen er på plass |
| Jobben kjører som utvikleren, ikke som en tjenestekonto | Følger av raden over | Jobben har alle utviklerens rettigheter, og Delta-historikken viser brukeren som den som skrev | `run_as` en service principal og overføre eierskapet til tabellene |
| CI har `READ_FILES` på lakens storage credential og external location | Unity Catalog har ingen rettighet som bare gir lesetilgang til metadata for disse objektene | CI kan lese rå filer i laken. Akseptabelt fordi dataene er syntetiske | Med ekte data: flytte disse objektene til en egen Terraform-modul som CI ikke kjører `plan` på |
| PR-bygg leser umaskert bronze | Ingen kolonnemasker uten steg 4 | Greit for syntetiske data, ikke for ekte personopplysninger | Med steg 4: CI-identiteten i en gruppe uten tilgang til personopplysninger i klartekst |
| `sp-mcp-reader` får grants direkte, ikke via gruppe | Workspace-lokale grupper kan ikke brukes i UC-grants, og kontogrupper finnes ikke uten steg 4 | Avvik fra «grupper, ikke personer» | Medlem av `dbx_analysts` når steg 4 er på plass |
| Claude ser personopplysninger i gold | Ingen kolonnemasker uten steg 4 | Navn, adresse og e-post kan havne i samtaler med modellen | Eget skjema med views uten personopplysninger, bare det får leseren |
| MCP via workspace-endepunkter, ikke Unity Gateway | Gateway-ruten krever account admin | Ingen sentrale policyer, tracing eller godkjenning av destruktive kall på MCP-nivå | Unity Gateway når account admin er tilgjengelig |
| Genie-rommet er ikke i Terraform | `databricks_genie_agent` bruker Genie Agent-API-et, som ikke finnes i dette workspacet | Rommet deployes med `mcp/deploy_genie.py`. Definisjonen er likevel i Git og går via PR | Terraform-ressurs når API-et er tilgjengelig |

## Opprydding

Alt skal kunne rives med `terraform destroy`, i motsatt rekkefølge av oppsettet: først
`infra/02-databricks/`, så `infra/01-azure/`. State-kontoen fra `infra/bootstrap/` slettes til slutt
manuelt. Sjekk kostnadsoversikten i Azure etterpå.

CI-appen er ikke laget med Terraform, så den må slettes for seg. Slett rolletildelingene først. Ellers blir de
liggende igjen som «Unknown» etter at appen er borte:

```powershell
$APP = az ad app list --display-name "gh-dbxprosjekt-ci" --query "[0].appId" -o tsv
az role assignment list --assignee $APP --all --query "[].id" -o tsv | ForEach-Object { az role assignment delete --ids $_ }
az ad app delete --id $APP
```

Steg 6: `terraform destroy` fjerner dashboardet, mappen `/Regnskap`, `sp-mcp-reader` og grantene. Genie-rommet
er ikke i Terraform. Slett det først i UI-et (Genie → rommet → ⋮ → Delete) eller med
`DELETE /api/2.0/genie/spaces/<id fra mcp/genie-space.id>`. Slett `mcp/.env`.
