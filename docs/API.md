# Eneco Belgium portal API

Reverse engineered from the production bundle of `https://eneco.be` on 2026-08-21,
then confirmed against a live account the same day: the sign in sequence, the
discovery chain, and a real submission that was accepted and read back.

The site ships source maps (`/_next/static/chunks/<chunk>.js.map`) that still contain
`sourcesContent`, so the notes below come from the original TypeScript rather than from
guesswork. Anything not backed by that source is marked *unverified*.

## Hosts

| Purpose | Host |
| --- | --- |
| Web app / auth broker | `https://eneco.be` (`https://www.eneco.be` 302s to it, preserving the query string) |
| Okta | `https://login.eneco.be` |
| REST API | `https://api-prd.be-digitalcore.enecogroup.com` |

The web app is Next.js with `trailingSlash` enabled: `/api/auth/session` 308s to
`/api/auth/session/`. Always request the trailing slash.

## Authentication

The site uses NextAuth with an Okta OIDC provider. `pages/login.tsx` does nothing but
call `signIn('okta', { callbackUrl })`, and `pages/[[...route]].tsx` hands
`useSession().data.accessToken` to the API client provider, which sets
`Authorization: Bearer <accessToken>` on every REST call.

OAuth parameters, read from a live `/api/auth/signin/okta/` response:

| Field | Value |
| --- | --- |
| Authorization server | `https://login.eneco.be/oauth2/aus1bzuoqpLj3XGl5417` |
| `client_id` | `0oalhj5pyeAf2hECZ417` |
| `redirect_uri` | `https://www.eneco.be/api/auth/callback/okta` |
| `scope` | `openid email profile` |
| `response_type` | `code` |
| PKCE | S256, generated and stored server side |

State, nonce and the PKCE verifier are held in `__Secure-next-auth.*` cookies, so a client
only needs a cookie jar. It never has to implement PKCE itself.

### Sequence

1. `POST https://login.eneco.be/api/v1/authn`
   with `{"username": ..., "password": ..., "options": {...}}`.
   Returns `{"status": "SUCCESS", "sessionToken": "..."}`.
   Any other `status` (`MFA_REQUIRED`, `PASSWORD_EXPIRED`, ...) needs a browser.
2. `GET https://eneco.be/api/auth/csrf/` to obtain a CSRF token and its cookie.
3. `POST https://eneco.be/api/auth/signin/okta/`
   (form encoded: `csrfToken`, `callbackUrl`, `json=true`).
   Returns `{"url": "<authorize URL>"}` and sets the state/nonce/PKCE cookies.
4. `GET https://login.eneco.be/login/sessionCookieRedirect?token=<sessionToken>&redirectUrl=<authorize URL>`,
   following redirects. Okta exchanges the one-shot session token for a session cookie,
   `/authorize` issues the code, and the redirect chain ends at
   `/api/auth/callback/okta`, where NextAuth writes the session cookie.
5. `GET https://eneco.be/api/auth/session/` returns the session JSON, including
   `accessToken`.

Requesting `/authorize` without a session renders the Okta hosted sign in widget
(HTTP 200 with a `stateToken`), so step 4 is what turns the flow headless.

The session cookie is chunked (`__Secure-next-auth.session-token.0`, `.1`, ...); a cookie
jar handles that transparently.

### Account claims

Account numbers are not exposed by any REST endpoint. They travel in the NextAuth JWT and
reach the page through `getServerSideProps`, which serialises them into `__NEXT_DATA__`.
Fetching `https://eneco.be/fr/my-eneco/dashboard/` with the session cookie and reading
`props.pageProps.accounts` yields:

```json
[{ "crmAccountNumber": "...", "alias": "...", "role": "owner|editor|reader" }]
```

The equivalent API shape is `CrmAccountClaimDto` (`crmAccountNumber`, `alias`,
`accessType` in `Read|Write|Owner`).

## REST API

Base path: `/eneco-be/xapi/site/api/v1`. Every response body is wrapped once:

```json
{ "data": { ...payload... } }
```

Errors are wrapped twice:

```json
{ "errors": { "errors": { "Validation": ["MeterReading.AlreadyExists"] } } }
```

`Validation` is not the only kind: the website's itsme link reads its codes from
`Unexpected` the same way. The integration reports the codes of any other kind, and
the keys of a body that is wrapped only once, by name alone. It leaves out free text,
which may quote what was sent, and any key without a letter in it.

### `GET /accounts/{accountNumber}/delivery-addresses`

`ListContractAddressesResponse`:

```json
{ "addresses": [ { "id": "<64 hex>", "address": "...", "hasActiveContracts": true,
                   "details": { "street": "", "houseNumber": "", "bus": null,
                                "postalCode": "", "municipality": "" } } ] }
```

`id` is what the portal puts in the `?address=` query parameter.

### `GET /accounts/{accountNumber}/delivery-addresses/{addressIdentifier}/service-delivery-points`

`GetServiceDeliveryPointOverviewForAddressResponse`:

```json
{ "serviceDeliveryPoints": [ { "contractId": "", "ean": "", "type": "Electricity|Gas|Both|Unknown",
                               "meterType": "Analogue|Digital|DigitalNightExclusive|Unknown",
                               "meterRegisterTypes": ["Single|Day|Night|ExclusiveNight"],
                               "meterRegime": { "current": "NotApplicable|Smr1|Smr3" } } ] }
```

### `GET /accounts/{accountNumber}/meter-readings/registers?ean=<ean>`

`AvailableMeterRegistersResponse`, the authoritative list of registers a reading may be
submitted for:

```json
{ "ean": "", "meterNumber": "", "energyType": "Electricity",
  "meterType": "Digital", "meterRegime": "Smr3", "hasInjection": true,
  "registers": [ { "meterTimeFrameType": "TH|HI|LO|EX",
                   "direction": "OffTake|Injection" } ] }
```

### `GET /accounts/{accountNumber}/meter-readings?eans=<ean>`

Array of `MeterReadingResponse`:

```json
{ "ean": "", "date": "yyyy-MM-dd", "registeredDate": "yyyy-MM-dd",
  "meterReadingType": "Official|Informative|CustomerAdded|RLP",
  "utilityType": "Electricity|Gas",
  "indexValues": [ { "value": 0, "meterTimeFrameType": "HI", "direction": "OffTake",
                     "isValidated": true, "meterNumber": "", "reason": "..." } ] }
```

The `Official` readings are the ones a yearly bill is settled between: the one
dated the day after a bill's last day closes it. Seen on 2026-11-26, the index
differences between two of them gave a bill's kWh to the unit, offtake and
injection alike. A reading dated D is the index as D starts.

### `POST /accounts/{accountNumber}/meter-readings`

The body is a JSON **array**, one entry per register, of `AddMeterReadingRequest`:

```json
[ { "accountNumber": "...", "meterNumber": "...", "readingValue": 12345, "ean": "...",
    "meterTimeFrameType": "HI", "registeredDate": "2026-08-21",
    "utilityType": "Electricity", "direction": "OffTake" } ]
```

`meterNumber` is the one the registers endpoint above reports, and the website sends
`''` when it has none. These notes were first taken without it, and the live
submission of 2026-08-21 that confirmed them did not send it. The website has sent it
since the redeploy of 28 October 2026, when the site moved to Turbopack, and from the
next evening on a submission without it came back as HTTP 400 with no validation
code. Whether the backend checks the value or only that the field is there is
*unverified*.

`readingValue` is an `int32`; the form widget is configured with
`maximumFractionDigits={0}`, so only whole units are accepted. Success is HTTP 200
with an empty body.

A submitted reading comes back from the history endpoint as `meterReadingType`
`CustomerAdded`, with both `date` and `registeredDate` set to the date that was
sent. Eneco does not record a reading of its own every day, so
`MeterReading.AlreadyExists` only fires when a reading already exists for that
exact date, not as a matter of course.

### `GET /accounts/{accountNumber}/delivery-addresses/{addressIdentifier}/invoices`

Read from the website's `InvoiceOverview.tsx` and confirmed against a live
account on 2026-11-24. Query: `InvoiceFromDate` and `InvoiceToDate`
(`yyyy-MM-dd`, a two year window was accepted) and `ShowActiveContractsOnly`.
Without the dates every invoice since the contract began came back, which is
how the integration asks: a year of bills can reach back further than two
years.

```json
{ "invoices": [ { "invoiceId": "", "invoiceType": "YearlyBill",
                  "invoiceEnergyType": "Electricity|Gas|Both|Unknown",
                  "invoiceStatus": "Paid", "invoiceDate": "2026-04-26T00:00:00+00:00",
                  "invoicingPeriodStartDate": "", "invoicingPeriodEndDate": "",
                  "dueAmount": -234.09, "paidAmount": 0, "openAmount": 0,
                  "paymentMethod": "", "dueDate": "", "paymentDate": "",
                  "billingAccountNumber": "", "billInserts": [],
                  "documents": [ { "documentType": "Invoice", "url": "" } ] } ] }
```

`invoiceType` is one of `AdvanceInvoice`, `MonthlyBill`, `YearlyBill`,
`ClosingBill`, `IntermediaryInvoice`, `CorrectionInvoice`, `Invoice` and
`CollectionLetter`. `invoicingPeriodEndDate` is the day after the last day billed.
The website offers for download the first document whose type is not
`DynamicBill` or `SimplifiedBill`. No amount other than the totals above is in
the JSON: what was billed, at what price, is only in the PDF.

On a settlement bill `dueAmount` is the balance the PDF prints, VAT included:
the cost of the period less the advances it settles, negative for a refund.
It is not rounded. Checked against eight bills from 2023 to 2026: it matches
to the cent on the two issued since December 2025, and is 0,01 to 0,05 EUR
off on the six older ones (919.0354 for 918,99 printed). An `Invoice` seen
once was a credit note for the federal basic energy allowance of 2023.

### Bill documents

A document `url` points at the website, not the API:
`https://eneco.be/api/my-eneco/download/<id>?accountNumber=...&fileId=...`. It
answers 308 to add the trailing slash, then serves the PDF to the NextAuth
session cookie; the bearer token is not needed. The bill is in the customer's
language. Its billing lines are printed one per row, in blocks of energy,
network and taxes, each followed by its subtotal, the three repeated for each
part of a split period:

```text
Conso. simple 01/01/2026 - 31/01/2026 195,80 kWh 15,89 €c 6% € 31,11
Tarif prosumer plafonnement 01/01/2026 - 31/01/2026 6% € -36,92
Total coût de l'énergie Eneco (hors TVA) € 348,51
```

Electricity bills also carry the type of each line in hidden text after it,
in Dutch whatever the bill's language (`ItemTypeSys: Distributie variabel (per kWh)`).
Eight settlement bills from 2023 to 2026, electricity and gas, all read this
way and added up to the totals they print.

### `GET /accounts/{accountNumber}/contracts/{contractNumber}/products`

`contractNumber` is the `contractId` of a service delivery point. Read from
`ProductDetail.tsx`, confirmed live on 2026-11-24:

```json
{ "contractId": "", "type": "Electricity", "activeFrom": "2020-01-01",
  "tariff": { "product": "ENECO_POWER_FLEX", "productType": "Variable",
              "isSocialTariff": false,
              "currentTariff": [ { "startDate": "2023-01-01T00:00:00+00:00",
                                   "tariffCardByLanguage": [
                                     { "language": "NL", "type": "Normal",
                                       "tariffCard": "https://cdn.eneco.be/downloads/nl/general/tk/BC_032_012210_NL_ENECO_POWER_FLEX.pdf" } ] } ] },
  "meter": { "meterType": "Digital", "service": "CompensatedOfftake",
             "invoiceFrequency": { "current": "Yearly" } },
  "tariffChartStartDate": "2023-01-01", "nextRenewalDate": "2027-01-01" }
```

`tariffCard` names the card the contract is billed on: `012210` is issue 01 of
October 2022. A Flex contract seen on 2026-11-24 was still billed on that card,
formula and fee, for January 2026, when the card Eneco published that month
printed another.

### `GET /accounts/{accountNumber}/delivery-addresses/{addressIdentifier}/advance-amounts`

The advances page. Read from the portal's `useAdvances.tsx` and called live
on 2026-11-26:

```json
{ "advancePayments": [
    { "contractDetails": { "contractNumber": "", "contractStartDate": "2020-01-01",
                           "contractExpiryDate": null },
      "meterDetails": { "ean": "", "meterType": "Digital|Analogue", "isBudgetMeter": false,
                        "energyType": "Electricity", "serviceComponent": "CompensatedOfftake",
                        "invoiceFrequency": "Yearly", "meterReadingMonth": 1,
                        "yearlyBillMonth": 2 },
      "details": { "currentAmount": 56.51, "minAmount": 277, "maxAmount": 2500,
                   "recommendedAmount": 554.43, "recommendedAmountError": null,
                   "monthsUntilMeterReadingMonth": 3,
                   "amountDueForMeterReadingMonth": 1663.29, "isDefaulter": false,
                   "notAvailable": false, "lastChangedOn": "" } } ],
  "totals": { "currentAmount": 356.51, "minAmount": 430, "maxAmount": 2500,
              "recommendedAmount": 861.13 } }
```

`recommendedAmount` is `amountDueForMeterReadingMonth` divided by
`monthsUntilMeterReadingMonth`, to the cent, and the portal's expected
regularisation is `currentAmount` times those months less the amount due.
`meterReadingMonth` is the month of the reading that closes the period: 1 for
an electricity meter read on 1 February, and for a gas meter last read on 17
December. On a
`CompensatedOfftake` contract the amount due counts offtake without netting
injection.

The same path takes a POST that sets an advance, read from
`EditAdvancePayments.tsx`: `{"amount": 287.91, "type": "Granular", "ean": ""}`
for one contract, or `{"amount": 0, "type": "Global"}` for the address, which
Eneco splits itself. Tried on 2026-11-26 for one gas contract: it answered with
no body, and the contract's `currentAmount` read 287.91 at once with
`changeRequested: true`. Decimals were taken, and neither the address total's
`minAmount` nor the other contract's, below its own floor, stopped it. The
portal's edit page allows a change only on yearly invoicing, for a user who is
not a reader, with no `isDefaulter`, no vacancy (`vacancyUntil` today or later,
or `vacancyChangeRequested`), no `notAvailable`, and no `recommendedAmountError`
among `InvoiceOrEndnoteNeedsToBeCreatedFirst`, `NoContractorFoundForConnection`
and `LastAdvanceDatetimeEqualToBillingDate`. `minAmount` is about half of
`recommendedAmount` and `maxAmount` five times it, at most 2 500. This
integration sends the Granular POST only when its advance button is pressed,
and never the POSTs of `.../advance-amounts/simulate/global`,
`.../update-multiple`, `.../vacancy` or
`/accounts/{accountNumber}/advance-amounts/recommended`.

### `GET /accounts/{accountNumber}/delivery-addresses/{addressIdentifier}/consumption`

The consumption page, read from `StandardConsumptionData.tsx`, with
`consumptionType` (`Electricity`, `Injection`, `Gas` or `Total`),
`displayMode=Consumption`, `timeFrame` (`Monthly`, `Yearly`, `Daily`, ...),
`startDate`, `endDate` and `meterNumber`, the `meterNumber` of a service
delivery point:

```json
{ "periods": [ { "startDate": "2026-06-01T00:00:00+02:00",
                 "endDate": "2026-07-01T00:00:00+02:00",
                 "data": [ { "energyType": "Electricity", "direction": "OffTake",
                             "meterTimeFrameType": "HI", "basedOn": "Official",
                             "value": 51.56, "isValidated": true } ] } ] }
```

`Electricity` and `Injection` both return the four registers. The months are
the portal's spread of its readings: offtake follows the seasons, but
injection is spread flat between two readings until daily ones are sent, and
gas months do not add up to a bill's kWh where a bill starts or ends mid
month. Good for the shape of a year, not for what a period used. The last
month is cut at `endDate`: asked to 16 December 2025, December came back as
1 370 kWh, against 2 754 asked to the 31st.

### Advance invoice documents

An `AdvanceInvoice` for both energies (`invoiceEnergyType` `Both`) prints each
energy's share before and with VAT, `Électricité € 53,32 € 56,51` and
`Gaz € 235,11 € 249,20`, or in 2025 `Électricité € 94,35 hors TVA € 100,00
TVA incl.`. The shares add up to the invoice's `dueAmount`, which
`McsCmBilTotalAmountInclVAT` repeats in hidden text. `txtTotalAmount` is not
that total: it is what is left to pay once a refund due is taken off, -0,85
on an advance of 233,24 sent with a refund of 234,09. Only French ones have
been read.

## eMobility portal

Read from the production bundle of `https://my.eneco-emobility.com` on
2026-12-01 (`/edriver-portal/assets/index-*.js` and its lazy chunks, no source
maps), then confirmed against a live account the same day, first by reading only,
then by sending two change requests.

| Purpose | Host |
| --- | --- |
| Single page application | `https://my.eneco-emobility.com` (`/edriver-portal/` for drivers) |
| Okta (Identity Engine org) | `https://login.eneco-emobility.com` |
| REST API | `https://connect.eneco-emobility.com/cpm/v1` |

### Sign in

The application signs in with `signInWithRedirect` and PKCE, authorization
server `https://login.eneco-emobility.com/oauth2/aus30zl81miC6ew6n417`,
`client_id` `0oa32et3kytG1xJmp417`, `redirect_uri`
`https://my.eneco-emobility.com/login`, scopes `openid profile offline_access`.
Without a browser:

1. `POST /api/v1/authn` with the username and password gives `SUCCESS` and a
   `sessionToken`, as on the energy org; a wrong password is a 401.
2. `GET /oauth2/<server>/v1/authorize` with `response_type=code`,
   `response_mode=query`, `prompt=none`, the PKCE challenge, a state and the
   `sessionToken` answers 302 to the `redirect_uri` with `code` and `state`.
3. `POST /oauth2/<server>/v1/token` with `grant_type=authorization_code`, the
   code, the verifier and the `client_id` (a public client, no secret) gives a
   bearer token for 3600 s. No refresh token comes with it, even with
   `offline_access` asked for: the token grants `openid profile` only.

The API answers 401 without a token. Every answer is wrapped as
`{"value": {"data": ...}, "statusCode": 200}`. The wrapper's status has only
been seen to repeat the HTTP one; the client takes an error told there under
an HTTP 200 for an error all the same.

### `POST /products/get-products/`

Body `{"identityType": "contact"}`. `data.chargeStations[]` carries `id`
(`ENE...`), `name` and `tariff_details`:

| Field | Meaning |
| --- | --- |
| `reimbursement_amount` | Euro per kWh reimbursed now |
| `reimbursement_tariff` | Its code, `RP044` for 0.44; a `B` second letter means VAT excluded, a code with `CREG` the regulator's rate |
| `reimbursement_tariff_can_be_updated` | Whether the driver may change it |
| `min_tariff`, `max_tariff` | Bounds the form enforces (0.10 and 0.99 seen) |
| `is_dynamic`, `has_dynamic` | Reimbursed on the dynamic tariff, or allowed to be |

### `GET /actionschedulers/reimbursement/{chargeStationId}`

The change waiting for its day: `run_date`, `reimbursement_amount`,
`set_dynamic`, `procurement_fee`, all null when none waits. The page also takes
a 404 as none.

### `POST /actionschedulers/reimbursement`

What the page's *edit* form sends for a fixed amount:

```json
{
  "charge_station_id": "ENE...",
  "run_date": "2026-11-30T23:00:00.000Z",
  "reimbursement_amount": 0.52,
  "set_dynamic": false
}
```

`run_date` is the midnight of the chosen day in the browser's zone, printed in
UTC by `toISOString()`. The earliest day the form offers is today. While a
change waits the page sends the same fields without `charge_station_id` as
`PATCH /actionschedulers/reimbursement/{chargeStationId}` instead, and it takes
a 400 on the POST whose error says "already has a running scheduler" the same
way (*unverified*: read from the page, not seen).

Sent from the integration's client on 2026-12-01, twice within a minute, with the day's
midnight as `run_date` (0.52 to 0.51 at 14:16:33 UTC, then back to 0.52 at 14:17:11):

- both were accepted, the second while the first was not yet shown as current;
- for a few seconds after a request the change is listed as waiting, with its `run_date`
  and amount, then no longer;
- it is in the history 4 to 8 seconds after it was accepted, and not before: a read one
  second after the first request still showed neither;
- the history's `old_reimbursement_tariff` is the amount asked for before it, not the
  one shown as current: the entries were 0.44 to 0.52, 0.52 to 0.51, 0.51 to 0.52;
- `reimbursement_amount` in `tariff_details` kept showing 0.52 throughout. That morning it
  had kept 0.44 for about three hours after a change to 0.52, so it follows the history
  with a long delay.

### `GET /chargestation/reimbursementtariffaudithistory/{chargeStationId}`

`data.data[]` with `modified_on` (ISO, UTC), `old_reimbursement_tariff`,
`new_reimbursement_tariff` and `modified_by`. A change appears here as soon as it
is asked for.

### Charge points and charge cards

`POST /products/get-products/` also lists, for each charge station, its `evses[]`: `uid`,
`status` (`AVAILABLE` and `CHARGING` seen; the page lowers it and knows `available`,
`preparing`, `charging`, `suspendedevse`, `suspendedev`, `finishing`, `reserved`,
`unavailable`, `faulted`, `outoforder`, `unknown` and `occupied`), `last_updated`,
`idle_since` and its
`connectors[]`. `GET /chargestation/evse/{evseUid}` gives the same for one charge point,
with the address of the station. The page reads it again every four minutes.

`data.tokens[]` are the charge cards of the login: `id` (the contract id, `BE-...`),
`name`, `startDate`, `endDate`, `agreementState` and the driver and employer they belong to.
A company card has `edriverEmployer` and `customerReference` set and a company as
`relationName`; a private one has neither, and the driver as `relationName`. Nothing in a
charge tells them apart: a charge at home has a `customer_total`, and the station's list a
`total_reimbursement_cost`, at the reimbursement rate whichever card made it.

### `POST /chargesessionsoverview/evcoid/search`

The charges made with a card. Body, the times local and without a zone:

```json
{
  "startDate": "2026-09-01T00:00:00",
  "endDate": "2026-12-01T23:59:59",
  "evcoId": "BE-...",
  "useNewCalc": true
}
```

The answer is not wrapped like the others: `{"data": {"data": [...], "error": [...]}}`.
Each charge has `start_date_time` and `stop_date_time` (ISO, UTC), `total_energy` in kWh,
`customer_total` in EUR (at the home station, what is reimbursed), `cost_per_kwh`,
`evse_uid` and a `location` with `name`, `address`, `city`, `postcal_code` and
`coordinates`.

A search over more than a year is refused: 365 days answered, 366 gave HTTP 400 with
`{"errors": [{"errorField": "EndDate", ...}], "hasErrors": true}` saying the end date must
be at most a year after the start. A window lying years back is answered like any other,
which is how the integration reads every charge of a card when asked: a year a search,
back to the `startDate` of its token.

`POST /cdrs/evse/search` with `StartDate`, `EndDate` (ISO, UTC, as JavaScript prints
them) and `EvseUid` lists the charges at a charge point instead, whatever the card:
`{"data": [...]}` with `start_date_time`, `stop_date_time`, and `total_energy` and
`total_reimbursement_cost` as strings.

The status of a charge point can be left behind. On 2026-12-01 at 11:47 UTC it still read
`CHARGING` with `last_updated` 2026-11-30T17:49:05Z, the moment a charge began, while
that charge was listed as ended at 22:03:58Z and the car had been unplugged the evening
before, the card not scanned at the end. Both `get-products` and
`/chargestation/evse/{evseUid}` gave the same, and the page shows the field as it is. The
integration takes a busy status for over once a charge at the charge point ended after
`last_updated`. Two swipes of the card the next day, starting a charge and cutting it,
brought the status to `Available` (written in mixed case that time) with a new
`last_updated`, and cleared `idle_since`; no charge was listed for them.

The station object has a `status` of its own. It read `AVAILABLE` while the charge point
read `CHARGING` and still did once it was back to `Available`, so it does not follow the
car: most likely it says the station is in service (*unverified*, never seen otherwise).
