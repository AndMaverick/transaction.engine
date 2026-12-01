# Installation and quick start

## Requirements

- Python 3.13 or newer. This is the only version the software has been run on.
- Linux. It is the only platform tested. The data directory lock uses `fcntl`, so Windows is not supported.
- `curl` for the walk-through below.
- No third-party runtime packages. `pip install -e .` installs only this project.

## Install

```sh
git clone <your private repository location> transaction.engine
cd transaction.engine
python3 -m venv .venv
. .venv/bin/activate
pip install -e .            # runtime only
pip install -e '.[dev]'     # adds pytest, hypothesis and coverage for development
txe --version
```

For a reproducible development environment with pinned, hash-checked versions use `pip install --require-hashes -r requirements.lock` (see `DEPENDENCIES.md`).

## First session

The block below is executed by the test suite (`tests/test_quickstart.py`), exactly as written, against a throwaway directory and a free port. Every command in it was therefore run.

```sh quickstart
export PORT=${PORT:-8080}
export URL=http://127.0.0.1:$PORT

# 1. create the data directory; the platform administrator token is printed once
txe init --data ./data > platform.token 2>/dev/null
PLATFORM=$(cat platform.token)

# 2. run the service and wait until it is ready
txe serve --data ./data --port "$PORT" 2>service.log &
SERVER=$!
until curl -sf "$URL/readyz" >/dev/null; do sleep 0.2; done

api() {   # api TOKEN METHOD PATH [JSON-BODY [IDEMPOTENCY-KEY]]
  curl -s -X "$2" "$URL$3" -H "Authorization: Bearer $1" -H "Content-Type: application/json" \
       ${4:+-d "$4"} ${5:+-H "Idempotency-Key: $5"}
}
token() { python3 -c 'import sys, json; print(json.load(sys.stdin)["token"])'; }

# 3. an organisation with an administrator and an operator
api "$PLATFORM" POST /v1/orgs '{"org_id":"acme","name":"Acme Example"}'; echo
api "$PLATFORM" POST /v1/orgs/acme/principals '{"principal_id":"acme-admin","roles":["org_admin"]}'; echo
api "$PLATFORM" POST /v1/orgs/acme/principals '{"principal_id":"acme-ops","roles":["operator"]}'; echo
ADMIN=$(api "$PLATFORM" POST /v1/orgs/acme/principals/acme-admin/tokens | token)
OPS=$(api "$PLATFORM" POST /v1/orgs/acme/principals/acme-ops/tokens | token)

# 4. an open accounting period and three accounts
api "$ADMIN" POST /v1/orgs/acme/periods '{"period_id":"all","start":"2020-01-01","end":"2099-12-31"}'; echo
api "$ADMIN" POST /v1/orgs/acme/accounts '{"account_id":"bank","name":"Bank","currency":"USD","type":"asset","overdraft_limit":1000000000000}'; echo
api "$ADMIN" POST /v1/orgs/acme/accounts '{"account_id":"alice","name":"Alice wallet","currency":"USD","type":"liability"}'; echo
api "$ADMIN" POST /v1/orgs/acme/accounts '{"account_id":"bob","name":"Bob wallet","currency":"USD","type":"liability"}'; echo

# 5. fund Alice with a balanced journal entry: debit the bank, credit her wallet (100.00 USD)
api "$ADMIN" POST /v1/orgs/acme/entries '{"entry_id":"fund-1","effective_date":"2026-03-01","memo":"opening funds","lines":[
  {"account":"bank","side":"D","amount":10000,"currency":"USD"},
  {"account":"alice","side":"C","amount":10000,"currency":"USD"}]}'; echo

# 6. a transfer; repeating it with the same Idempotency-Key returns the same transaction
BODY='{"kind":"transfer","src":"alice","dst":"bob","amount":"25.50","currency":"USD"}'
api "$OPS" POST /v1/orgs/acme/transactions "$BODY" pay-0001; echo
api "$OPS" POST /v1/orgs/acme/transactions "$BODY" pay-0001; echo
api "$ADMIN" GET /v1/orgs/acme/accounts/alice; echo
api "$ADMIN" GET /v1/orgs/acme/accounts/bob; echo

# 7. ask the engine to verify the journal while it runs
api "$PLATFORM" POST /v1/admin/verify; echo

# 8. stop (SIGTERM drains requests, checkpoints and closes the journal), then verify and back up offline
kill -TERM $SERVER; wait $SERVER
txe verify --data ./data
txe backup --data ./data --dest ./backup
txe restore --backup ./backup --dest ./restored
txe verify --data ./restored
```

Notes on what happened:

- Step 1 prints the platform token to standard output once and never again; the journal stores only its hash. Keep it somewhere safe. The platform administrator can create organisations and credentials but cannot move money; the organisation roles do that.
- Amounts in requests are decimal strings (`"25.50"`) for transactions and integer minor units for journal entry lines (`10000` is 100.00 USD).
- Step 6's second call returns HTTP 200 with `"duplicate": true` and adds nothing to the journal.
- Everything the service logs is JSON on standard error (`service.log`).

## Where next

`API.md` for the HTTP interface, `OPERATIONS.md` for running it, `DEPLOYMENT.md` for containers.
