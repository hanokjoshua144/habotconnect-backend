# HabotConnect — LSA Service Booking Module

**Candidate:** D. Hanok Joshua Kanna
**Contact:** hanokkanna@gmail.com · [github.com/hanokjoshua144](https://github.com/hanokjoshua144)
**Position:** Python Backend Developer — Hiring Project (Habot 1.0)
**Date:** _[submission date]_

A production-style backend prototype for booking Learning Support
Assistants (LSAs), built with **Django + Django REST Framework**. It
implements a normalized schema, an overlap-safe booking API, an
N+1-free LSA search endpoint, and a webhook-driven payment state
machine — with an automated test suite and CI pipeline.

---

## 1. Why Django + DRF (MVT vs MVC)

Django was chosen over Flask for this project because the brief calls for
a **normalized relational schema with real invariants** (double-booking
prevention, payment/booking state coupling) — this is exactly what
Django's ORM, migrations, and `transaction.atomic()` + `select_for_update()`
tooling are built for, without hand-rolling a query builder or migration
system as you would in Flask + SQLAlchemy.

Django follows **MVT (Model–View–Template)**, not MVC:

| Layer | Django (MVT) | Classic MVC | Role here |
|---|---|---|---|
| Model | `models.py` | Model | `Parent`, `LSAProfile`, `BookingRequest`, `Payment`, `Skill` |
| View | `views.py` (DRF `APIView`/`GenericAPIView`) | Controller | Request handling, calls into `services.py`, returns serialized responses |
| Template | *(N/A — API only)* | View | Not used; DRF serializers play the "presentation" role, rendering JSON instead of HTML |

Django's "View" is effectively the MVC "Controller" (it contains
request-handling logic), and there's no MVT "Controller" because
**Django itself** (URL routing + the framework core) plays that role.
Since this is a pure JSON API, there's no template layer at all —
`serializers.py` is the closest analogue, converting model instances
into wire format.

Business logic (overlap checks, payment-gateway calls, webhook state
transitions) is deliberately **not** in `views.py` — it lives in
`bookings/services.py` so it's:
- independently unit-testable without spinning up HTTP requests,
- reusable from a management command, Celery task, or admin action later,
- easy to reason about inside a single `transaction.atomic()` block.

---

## 2. Database Schema

```
Skill ──────────────┐
                     │ (M2M)
Parent ──1:N──> BookingRequest <──N:1── LSAProfile ──M2M──> Skill
                     │
                    1:1
                     │
                  Payment
```

### Entities

| Entity | Purpose | Key fields |
|---|---|---|
| **Parent** | Guardian booking sessions | `user` (1:1 auth.User), `full_name`, `phone_number`, `address` |
| **LSAProfile** | Learning Support Assistant public profile | `user`, `full_name`, `hourly_rate`, `skills` (M2M), `is_active` |
| **Skill** | Normalized specialization tag (e.g. "Dyslexia Support") | `name` (unique) |
| **BookingRequest** | A requested session between a Parent and an LSA | `parent` (FK), `lsa` (FK), `start_time`, `end_time`, `status` |
| **Payment** | Payment record, 1:1 with a booking | `booking` (1:1), `amount`, `provider_transaction_id` (unique), `status` |

### Design decisions

- **`Skill` is a separate normalized entity + M2M**, not a comma-separated
  string on `LSAProfile`. This lets `GET /api/v1/lsas/search/?skill=X`
  run as an indexed `JOIN + WHERE`, instead of an unindexed `LIKE '%X%'`
  scan.
- **`Payment` is 1:1 with `BookingRequest`, not merged into it.** Payment
  provider state (`INITIATED` / `SUCCESS` / `FAILED`) and booking business
  state (`PENDING` / `CONFIRMED` / `CANCELLED` / `COMPLETED`) are
  different concerns that change for different reasons — keeping them
  separate means a future "refund" or "partial payment" feature doesn't
  require bolting extra columns onto `BookingRequest`.
- **All money fields use `DecimalField`**, never `FloatField`, to avoid
  binary floating-point rounding errors in currency math.
- **Composite index `(lsa, start_time, end_time)`** on `BookingRequest`
  mirrors the exact WHERE-clause shape of the overlap-detection query
  (see §3), so the DB can use an index range scan instead of a full
  table scan as booking volume grows.
- **`CheckConstraint(end_time > start_time)`** is a DB-level guard so a
  malformed row can never exist even if application-level validation is
  ever bypassed (e.g. a future data migration or admin script) — a
  Poka-Yoke (mistake-proofing) measure baked into the schema itself,
  not just into request validation.

### Migrations

Run with:
```bash
python manage.py makemigrations bookings   # already generated, included in repo
python manage.py migrate
```

---

## 3. Query Optimization (N+1 avoidance)

`GET /api/v1/lsas/search/` (see `bookings/views.py::LSASearchView`) is
built to stay at a **constant number of queries regardless of result
size**:

```python
qs = LSAProfile.objects.filter(is_active=True).prefetch_related("skills")
...
return qs.distinct().order_by("full_name")
```

- **`prefetch_related("skills")`** issues exactly **one** extra query
  (`SELECT ... FROM skill WHERE lsa_id IN (...)`) for the *entire page*
  of results, instead of the serializer triggering `lsa.skills.all()`
  once per row — which is the textbook N+1 bug (1 query for LSAs + N
  queries, one per LSA, for skills).
- **`.distinct()`** is required because filtering on `skills__name`
  performs a JOIN that can duplicate an LSA row if it matches on more
  than one skill in a hypothetical multi-skill filter.
- Filtering (`is_active`, `skills__name`, `hourly_rate` range) happens
  **in the database** via indexed columns, not in Python after fetching
  every row.
- **Verified by a real test**, not just a code comment:
  `test_lsa_search_does_not_trigger_n_plus_1` in `bookings/tests.py`
  uses `pytest-django`'s `django_assert_max_num_queries` fixture to
  assert the endpoint stays within a fixed query budget (4 queries:
  count + LSA select + skills prefetch + implicit savepoint) even with
  10 LSAs × 2 skills each. Without `prefetch_related`, this same test
  would fail with 12+ queries.

`POST /api/v1/bookings/` uses a matching pattern for the overlap check —
a single indexed query
(`WHERE lsa_id = ? AND start_time < ? AND end_time > ?`) wrapped in
`select_for_update()` inside `transaction.atomic()`, so double-booking
is prevented **atomically** rather than via a racy
"check-then-insert" pair of separate queries (see §4).

---

## 4. API Endpoints

### `POST /api/v1/bookings/`
Creates a booking request and prevents double-booking.

**Request:**
```json
{
  "parent": 1,
  "lsa": 3,
  "start_time": "2026-09-01T10:00:00Z",
  "end_time": "2026-09-01T11:00:00Z",
  "notes": "First session, please bring assessment notes."
}
```

**Responses:**
| Status | Meaning |
|---|---|
| `201 Created` | Booking created with `status: "PENDING"` |
| `400 Bad Request` | Invalid payload (e.g. `end_time <= start_time`, inactive LSA) |
| `409 Conflict` | Requested window overlaps an existing PENDING/CONFIRMED booking for that LSA |

**Concurrency safety:** two simultaneous requests for the same
overlapping slot cannot both succeed — `services.create_booking()` runs
the overlap check and the insert inside one `transaction.atomic()` block
with `select_for_update()` on the matching rows, so the second request
blocks until the first commits, then correctly sees the conflict. A
naive "check, then insert" implemented as two separate queries in a view
would have a race condition (TOCTOU) here.

### `GET /api/v1/lsas/search/`
Lists active LSAs, optionally filtered.

| Query param | Example | Behavior |
|---|---|---|
| `skill` | `?skill=Dyslexia%20Support` | Exact (case-insensitive) skill name match |
| `min_rate` / `max_rate` | `?min_rate=30&max_rate=50` | Hourly rate range |

Paginated (`PageNumberPagination`, 20/page). See §3 for the query-count
guarantees.

### `POST /api/payments/webhook/`
Receives payment success/failure events from the (mocked) payment
gateway and transitions the booking accordingly.

```json
{
  "transaction_id": "txn_abc123",
  "status": "SUCCESS",
  "signature": "<hmac-sha256 of 'transaction_id:status' keyed with PAYMENT_WEBHOOK_SECRET>"
}
```

| Event `status` | Booking transition |
|---|---|
| `SUCCESS` | `PENDING → CONFIRMED` |
| `FAILED` | `PENDING → CANCELLED` |

- **Signature verification** (`_verify_webhook_signature` in
  `views.py`) rejects spoofed calls with `403 Forbidden` before any
  state is touched.
- **Idempotent**: `services.apply_webhook_event()` only applies a state
  transition if the payment isn't already in that terminal state —
  payment providers routinely redeliver webhooks, and double-applying a
  transition would be a real bug (e.g. double-confirming a refunded
  booking). Covered by tests.
- Unknown `transaction_id` → logged and `200 OK` returned anyway (tells
  the provider "received, stop retrying" rather than causing infinite
  webhook retries for a transaction we'll never recognise).

### Mock payment gateway integration
`bookings/services.py::MockPaymentGatewayClient` wraps outbound calls to
the (mock) payment provider via `requests`, with:
- a configurable timeout (`timeout=5`),
- `try/except requests.exceptions.RequestException` around the network
  call, logged via `logger.exception(...)` and re-raised as a clean
  `PaymentGatewayError` — callers never see a raw `requests` exception,
- `response.raise_for_status()` so non-2xx responses are treated as
  failures too.

---

## 5. Automated Testing

9 automated tests in `bookings/tests.py` (pytest + `pytest-django`),
covering the assignment's required success/edge/failure spread:

| # | Test | Type |
|---|---|---|
| 1 | `test_create_booking_success` | Success |
| 2 | `test_overlapping_booking_is_rejected` | Failure |
| 3 | `test_back_to_back_bookings_are_allowed` | Edge case |
| 4 | `test_lsa_search_filters_by_skill` | Success |
| 5 | `test_lsa_search_does_not_trigger_n_plus_1` | Performance regression guard |
| 6 | `test_webhook_success_confirms_booking` | Success |
| 7 | `test_webhook_failure_cancels_booking` | Success (failure-path event) |
| 8 | `test_webhook_invalid_signature_is_rejected` | Failure / security |
| 9 | `test_payment_gateway_client_raises_on_http_failure` | Failure (mocked network error) |

Run:
```bash
pytest            # all 9 tests
pytest -v         # verbose
```

---

## 6. Setup Instructions

```bash
# 1. Clone and enter the repo
git clone https://github.com/hanokjoshua144/habotconnect-backend.git
cd habotconnect_backend

# 2. Create and activate a virtual environment
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Apply migrations
python manage.py migrate

# 5. (Optional) seed demo Parents/LSAs/Skills for manual testing
python manage.py seed_demo_data

# 6. (Optional) create an admin superuser
python manage.py createsuperuser

# 7. Run the dev server
python manage.py runserver
```

API base URL: `http://127.0.0.1:8000/api/`

### Environment variables (production)
| Variable | Purpose | Dev default |
|---|---|---|
| `DJANGO_SECRET_KEY` | Django cryptographic signing key | dev-only fallback in `settings.py` |
| `DJANGO_DEBUG` | `True`/`False` | `True` |
| `DJANGO_ALLOWED_HOSTS` | Comma-separated allowed hosts | `*` |
| `PAYMENT_GATEWAY_URL` | Base URL of the payment provider | mock test URL |
| `PAYMENT_WEBHOOK_SECRET` | HMAC key for webhook signature verification | dev-only fallback |

### CI/CD
`.github/workflows/tests.yml` runs `python manage.py check`, applies
migrations against an ephemeral sqlite DB, and runs the full `pytest`
suite on every push and pull request.

---

## 7. Known Limitations & Production Hardening Notes

Being upfront about what this prototype intentionally simplifies, since
the brief asks for a 4–6 hour scope, not a production system:

- **Overlap prevention** is enforced via `select_for_update()` inside a
  transaction, which is correct but Postgres-specific tooling
  (`ExcludeConstraint` with `USING gist`) would push the same guarantee
  down to the database itself as a second line of defense — noted here
  rather than implemented, since it requires the `btree_gist` extension
  and isn't available on the sqlite dev database used for this
  submission.
- **Auth**: booking/search endpoints use `AllowAny` for ease of grading
  the API directly; in production these would require
  `IsAuthenticated` + object-level permission checks (a parent should
  only be able to create bookings as themselves).
- **Payment gateway** is mocked (`PAYMENT_GATEWAY_URL` points at a
  placeholder host); swapping in a real provider means replacing
  `MockPaymentGatewayClient` with that provider's SDK/signature scheme.
- **sqlite** is used for local dev/tests for zero-setup convenience;
  `DATABASES` in `settings.py` is a one-line swap to Postgres/MySQL for
  a real deployment.
