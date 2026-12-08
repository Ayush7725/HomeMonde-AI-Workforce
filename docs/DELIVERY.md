# Reaching the founder and following through

Three optional features, all off until a company's pack turns them on:

1. **Brief delivery:** daily, weekly and monthly briefs go out by email, WhatsApp or webhook.
2. **ClickUp handoff:** an approved action creates a ClickUp task, and optionally every approved decision does.
3. **Outcome tracking:** ClickUp status is polled, and each approved decision is judged by whether its alert went away.

Set `WORKFORCE_PUBLIC_URL` to the address people open the app at (for example `https://workforce.homemonde.in`).
Links in briefs and ClickUp tasks are built from it. Without it, messages still go out, with no links. A pack can
override it with `delivery.public_url`.

Secrets and phone numbers stay out of the pack: use `${ENV}` references. `token` fields refuse anything else.

## Brief delivery

```yaml
delivery:
  max_attempts: 5            # then it stops and tells you
  channels:
    - id: founder_email      # needed only when two channels share a kind
      kind: email
      to: [founder@homemonde.in]
      reports: [daily, weekly, monthly]
      hour: 8                # optional: not before this local hour
      email: {smtp_url: "${HOMEMONDE_SMTP_URL}", sender: brief@homemonde.in}

    - id: founder_whatsapp
      kind: whatsapp
      to: ["${FOUNDER_WHATSAPP}"]   # full international number, e.g. +9198XXXXXXXX
      reports: [daily]
      whatsapp:
        phone_number_id: "${WHATSAPP_PHONE_NUMBER_ID}"
        token: "${WHATSAPP_TOKEN}"
        template:
          name: founder_brief
          language: en
          body: [title, top1, top2, top3, link]   # what fills {{1}}, {{2}}, ... in order

    - id: ops_hook
      kind: webhook
      to: ["${OPS_WEBHOOK_URL}"]
      reports: [weekly]
      secret: "${OPS_WEBHOOK_SECRET}"             # X-Workforce-Signature: sha256=<HMAC of the body>
```

`body` can use `title`, `overview`, `top1`, `top2`, `top3` and `link`. Set `link_button: true` if the template has a URL
button ending in a variable, such as `https://workforce.homemonde.in/#/reports/{{1}}`; the report id fills it.

**What is sent.** Email and webhooks carry the brief's verified lines, each linked to its task. WhatsApp carries a title,
the three most urgent lines and a link. The wording model's rewording and overview are not used outside the app. What a
`sensitive` employee (HR) found is left out and counted, unless the channel sets `include_sensitive: true`. Channel
recipients are not access-checked per item, so list only people who may see every other area.

**Delivery states**, shown to owners as `deliveries` on `GET /api/reports/{id}`, with masked recipients:

| Status | Meaning |
| --- | --- |
| `PENDING` | Waiting for its hour or its next retry. |
| `SENDING` | Claimed and in progress. |
| `SENT` | The service accepted it, and gave a message id in WhatsApp's case. This does not prove it reached the phone or inbox. |
| `FAILED` | Rejected, or out of retries. Raises an event and a notification. |
| `UNCONFIRMED` | The send went out and no answer came back, so it may have arrived. It is not repeated automatically. Raises an event and a notification. |

Retries wait 1, 5 and 15 minutes, then 1 and 3 hours. A rejection that would only repeat (bad credentials, an unknown
template) fails at once. An owner can send a `FAILED` or `UNCONFIRMED` delivery again with
`POST /api/deliveries/{id}/resend`. A brief more than 2 days old is reported as not sent rather than sent late.

**Good to know**

- A brief made by hand in the app counts as that day's brief and goes out too, once.
- Recognising a recipient uses `WORKFORCE_SECRET_KEY`. If you change that key on a day a brief has already gone out, that
  day's brief can go out again. Set the key before turning delivery on; without it, the stored recipient key could be
  reversed by trying every phone number.

### Getting WhatsApp credentials (allow several days)

1. Create a Meta Business account and complete **business verification** in Business Manager.
2. At developers.facebook.com create an app of type Business and add the **WhatsApp** product.
3. **Register a phone number** that is not in use on the WhatsApp apps. Note its **phone number id**
   (`WHATSAPP_PHONE_NUMBER_ID`).
4. Create a **system user** in Business Manager with `whatsapp_business_messaging` permission and generate a permanent
   token (`WHATSAPP_TOKEN`). The temporary token on the app page expires within a day.
5. Submit a **message template** for approval. Messages started by the business outside the 24-hour window can only use
   an approved template, so nothing is delivered until this is done. For example, a Utility template named
   `founder_brief`:
   ```
   {{1}}
   1. {{2}}
   2. {{3}}
   3. {{4}}
   Open: {{5}}
   ```
6. Have the founder's number opt in, and check the per-message charges for the template's category.

The platform keeps each template parameter short enough to stay under Meta's 1024-character body limit with room for
your fixed text. `api_version` defaults to `v25.0`; Meta retires versions, so review it about once a year.

## ClickUp handoff

```yaml
clickup:
  token: "${CLICKUP_TOKEN}"
  list_id: "901234567"
  assignees:                       # approver's email first, then the action's area
    founder@homemonde.in: 1234567
    procurement: 7654321
  default_assignee: 1234567        # optional; otherwise the task has no assignee
  due_days: 3                      # days from approval
  priorities: {CRITICAL: 1, HIGH: 2, MEDIUM: 3, LOW: 4}   # 1 urgent ... 4 low
  tags: [ai-workforce]
  idempotency_field: ""            # optional, see below
  follow_up_decisions: true        # every approved decision also becomes a task
  poll_minutes: 30

actions:
  raise_clickup_task:
    label: Raise a task
    description: Hand this to the team in ClickUp
    handler: clickup
    clickup: {list_id: "901999", due_days: 1}   # optional overrides
    level: 2
    area: procurement
    params: {}
```

- **`handler: clickup`** runs under the usual approval and pre-action checks. The action counts as verified only when
  ClickUp returns a task id; a failure shows as a failed action that a person retries.
- **`follow_up_decisions`** queues a task for every approved decision, whatever its handler, including level 3 actions
  that people carry out themselves. The worker creates it afterwards with automatic retries, so a ClickUp outage never
  holds up a decision. It does not apply to rejected decisions, or to automatic level 1 actions, which have no approver.
  A failed follow-up raises an event and a notification and can be retried with
  `POST /api/approvals/{id}/follow-up/retry`.
- **No duplicates.** Each attempt is recorded before ClickUp is called. A retry first searches the list for the task an
  earlier attempt may have made and adopts it. By default it looks for a `workforce-key:` line that the platform adds to
  the description, so leave that line in place. For an exact search, create a Text custom field on the list and put its
  id in `idempotency_field`. If the search fails, nothing is created.
- What a `sensitive` employee found is not copied into ClickUp; the task links back to the app instead.

### Getting ClickUp credentials

- **Token:** ClickUp > avatar > Settings > Apps > API Token (`pk_...`). Tasks are created as that person, so a dedicated
  service user is cleaner. An OAuth app's access token also works.
- **List id:** open the list and copy the number after `/li/` in the address, or use "Copy link".
- **User ids:** `GET https://api.clickup.com/api/v2/team` lists members with their ids.
- **Field id (optional):** `GET https://api.clickup.com/api/v2/list/{list_id}/field`.

## Outcome tracking

```yaml
outcomes:
  window_days: 7   # how long an alert has to clear before the decision counts as not having worked
```

Housekeeping polls open ClickUp tasks every `poll_minutes` and closed ones daily, recording status and closed date, and
it never changes anything in ClickUp. Each approved decision then gets an outcome:

| Outcome | Meaning |
| --- | --- |
| `NOT_YET` | Inside the window, or no data has been read since the action. |
| `WORKED` | The alert's condition cleared on data read after the action. |
| `DID_NOT_WORK` | The alert was still there when the window ended. |
| `UNKNOWN` | It cannot be judged: no alert behind the decision, the action never ran, or no usable data after two windows. |

`WORKED` means the alert cleared after the action. It cannot prove the action is why.

Threshold rules are re-checked directly against their own condition. Other kinds of rule (conflicts, invoice matches,
duplicates) can only be judged when the rule raises the alert again, so without that they end as `UNKNOWN`. A closed
ClickUp task never makes a decision `WORKED` by itself: it records what people did, and the alert records what happened.
Tracking starts with decisions from the last two windows, so turning it on does not judge the whole archive.

The API adds `follow_up` and `decision_outcome` to every approval, and `GET /api/decisions` lists recent decisions with
them. Managers see only decisions from their own areas.
