# `/pyapiv2/search/stream` — Complete Reference for FSD

Everything the frontend needs to integrate with the streaming chat endpoint,
including the Google Docs / Notion integration feature.

**Companion docs:**
- [integration_flow_spec.md](integration_flow_spec.md) — backend contract with the FSD chat service
- [integration_flow_walkthrough.md](integration_flow_walkthrough.md) — implementation walkthrough

---

## Endpoint

```
POST https://tool.lawttorney.com/pyapiv2/search/stream
```

## Headers

| Header | Required | Value |
|--------|----------|-------|
| `X-API-Key` | ✅ | The Lawtech backend API key (shared separately) |
| `Content-Type` | ✅ | `application/json` |

## Request Body (JSON)

```json
{
  "Promptquery": "string (1-200000 chars)",
  "globalThreadId": "string (optional)",
  "preferred_language": "string (optional, ISO 639-1)",
  "integration_token": "string (optional, user's JWT)",
  "user_role": "lawyer | non_lawyer (optional)"
}
```

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `Promptquery` | string | ✅ | User's chat message. 1–200000 chars. |
| `globalThreadId` | string | optional | Omit for first turn (gets a new UUID + may hit cache). Pass to continue a thread. |
| `preferred_language` | string | optional | ISO 639-1 code (`"en"`, `"hi"`, `"ta"`, etc). Overrides auto-detection. |
| `integration_token` | string | optional | **User's JWT from the login endpoint.** Required only when you want Google Docs / Notion URL extraction. |
| `user_role` | string | optional | `"lawyer"` or `"non_lawyer"`, from the user's platform profile. Send it with every request once known; see `role_question` below. |

### When to send `integration_token`

Send it on **every chat turn** once the user is logged in. If the user's
message doesn't contain a URL, the backend simply ignores it — no harm, no
extra cost. If it does contain one, extraction kicks in.

### Example — first turn with URL

```json
{
  "Promptquery": "Draft a pricing policy using https://docs.google.com/document/d/abc123/edit",
  "integration_token": "eyJhbGciOiJIUzI1NiIs..."
}
```

### Example — follow-up turn

```json
{
  "Promptquery": "Now make it shorter",
  "globalThreadId": "8f3d1a2b-4c5e-6789-abcd-ef0123456789",
  "integration_token": "eyJhbGciOiJIUzI1NiIs..."
}
```

---

## Response: Server-Sent Events (SSE)

Response is `text/event-stream`. Each event is on its own `data: ...\n\n` line.
Parse JSON after `data: `.

### Event types — ordered by when they fire

| # | Event type | Always? | Purpose |
|---|------------|---------|---------|
| 1 | `thread_id` | ✅ | First event, gives you the UUID to pass on follow-up turns |
| 2 | `integration_status` | URL detected | "Checking Google/Notion connection..." |
| 3a | `integration_auth` | URL + not connected | User needs OAuth — includes `auth_url` |
| 3b | `integration_content` | URL + connected | Content was extracted successfully |
| 3c | `integration_error` | URL + FSD failure | Something broke on FSD side |
| 4 | `status` | periodic | Human-readable progress per agent node |
| 5 | `progress` | periodic | Detailed progress with step/substep |
| 6 | `context` | after memory | Info about query rewriting + history |
| 7 | `agents_planned` | after orchestrator | Which agents will run: `["Drafting"]`, `["Judgment", "Legislation"]` etc |
| 8 | `token` | streaming | Token-by-token LLM output (append to current response bubble) |
| 9 | `token_reset` | rarely | Clear the current accumulating response (agent restarted) |
| 10 | `drafting_progress` | drafting only | `{section, total, title, status, char_count?, error?}` — fires 2× per section (in_progress + completed/failed) |
| 11 | `draft_incomplete` | drafting error | Some sections failed; can retry via `/continue_draft` |
| 12 | `response` | always | Final synthesized response text (markdown) |
| 13 | `sources` | often | List of source citations (judgments, sections, etc) |
| 14 | `followup_suggestions` | always | 3 suggested next prompts |
| 15 | `role_question` | role not known | "Are you a lawyer or advocate?" Off unless the server sets `USER_ROLE_QUESTION=1` |
| 16 | `lawyer_offer` | known non-lawyer with a case | "Do you want us to recommend a lawyer for your case?" Off unless the server sets `LAWYER_OFFER=1` |
| 17 | `done` | ✅ | Last event. Contains final metadata |
| ⚠️ | `error` | on failure | Something went wrong mid-stream |

---

## Event shapes (what to parse)

### `thread_id` — save this for follow-ups
```json
{"type": "thread_id", "data": "8f3d1a2b-4c5e-6789-abcd-ef0123456789"}
```

### `integration_status` — show "detecting URL" indicator
```json
{
  "type": "integration_status",
  "provider": "google",
  "urls": ["https://docs.google.com/document/d/abc123/edit?usp=sharing"],
  "message": "Google link detected. Checking connection..."
}
```

- `provider` is `"google"` or `"notion"`
- `urls` is a **list** (user may paste multiple URLs)
- One event per provider — if user pastes 1 Google Doc + 1 Notion page, you get 2 events

### `integration_auth` — user needs to connect
```json
{
  "type": "integration_auth",
  "provider": "google",
  "auth_url": "https://accounts.google.com/o/oauth2/v2/auth?...",
  "message": "Please connect your Google account to access this content."
}
```

**What to do:**
1. Render a "Connect Google" button
2. On click: `window.open(auth_url, 'oauth', 'width=500,height=600')`
3. Wait for popup redirect → close popup → call `/pyapiv2/integration/poll` (see below)
4. After content is extracted, re-send the original message

### `integration_content` — content extracted, display confirmation
```json
{
  "type": "integration_content",
  "provider": "google",
  "title": "Pricing Document",
  "word_count": 1250,
  "message": "Extracted content from Pricing Document."
}
```

Show a chip: *"Pricing Document (1,250 words)"*.

### `integration_error` — FSD/network issue
```json
{
  "type": "integration_error",
  "provider": "google",
  "message": "Failed to get Google authorization URL."
}
```

Show a retry button.

### `status` — progress indicator
```json
{"type": "status", "agent": "orchestrator_plan", "message": "Planning search strategy..."}
```

Show agent label + message in a progress row.

### `progress` — granular progress (optional to display)
```json
{"type": "progress", "agent": "memory", "message": "Loading conversation history...", "ts": 1776089902.34, "step": "history"}
```

### `context` — memory/rewrite info
```json
{"type": "context", "query_rewritten": true, "effective_query": "What is bail under CrPC 437?", "history_turns": 2, "has_summary": false}
```

Useful to show "Based on previous messages, I understood: <effective_query>".

### `agents_planned`
```json
{"type": "agents_planned", "agents": ["Drafting", "Judgment"]}
```

Show agent chips early.

### `token` — streaming text
```json
{"type": "token", "content": "The "}
{"type": "token", "content": "defendant "}
{"type": "token", "content": "shall..."}
```

Append each `content` to the current response bubble.

### `drafting_progress`

Fires **twice per section**: once when generation starts (`status: "in_progress"`),
again when it finishes (`status: "completed"` or `status: "failed"`).

```json
// Section started
{"type": "drafting_progress", "section": 2, "total": 5, "title": "Pricing Tiers", "status": "in_progress"}

// Section finished successfully
{"type": "drafting_progress", "section": 2, "total": 5, "title": "Pricing Tiers", "status": "completed", "char_count": 1820}

// Section failed (rare; /continue_draft can retry these later)
{"type": "drafting_progress", "section": 2, "total": 5, "title": "Pricing Tiers", "status": "failed", "error": "<short error message>"}
```

**Recommended UI:** render a live checklist using the section number as a key,
updating each row's state based on `status`:

```
Drafting your partnership agreement...
  ● 1. Parties and Purpose         ✓ complete
  ● 2. Firm Details                ✓ complete
  ○ 3. Capital Contribution        in progress
  ○ 4. Management                  queued
  ○ 5. Dissolution                 queued
```

**Backward compatibility:** if you only read `section`, `total`, and `title`
(ignoring `status`), you get the same behavior as before Phase C shipped —
two events per section instead of one, but functionally equivalent. No
breaking change.

### `draft_incomplete` — partial draft, retry available
```json
{
  "type": "draft_incomplete",
  "failed_sections": [3, 5],
  "total_sections": 5,
  "completed_sections": [1, 2, 4]
}
```

Show a "Retry remaining sections" button → POST `/pyapiv2/continue_draft` with
the same `globalThreadId`.

### `response` — final clean response
```json
{"type": "response", "content": "# Pricing Policy\n\n## 1. Objective\n..."}
```

This is the full markdown output. If you've been streaming tokens, this matches
what you've built up — use it as the canonical final.

### `sources` — citations
```json
{
  "type": "sources",
  "data": [
    {"source_type": "judgment", "title": "Abc vs Xyz", "court_name": "Supreme Court", "year": 2023, "doc_link": "https://..."},
    {"source_type": "legislation", "title": "Section 437 CrPC", "content": ["..."]}
  ]
}
```

Render as a citations panel below the response.

### `followup_suggestions` — next-prompt chips
```json
{"type": "followup_suggestions", "data": [
  "Can this be used in High Court?",
  "What are the exceptions?",
  "Show me related Supreme Court judgments"
]}
```

Show as clickable chips that pre-fill the input.

### `role_question` — is the user a lawyer?
```json
{"type": "role_question", "data": {
  "question": "Are you a lawyer or advocate?",
  "options": [
    {"value": "lawyer", "label": "Yes, I'm a lawyer / advocate"},
    {"value": "non_lawyer", "label": "No"}
  ],
  "guess": "non_lawyer", "confidence": 0.4, "signals": ["own personal matter"]
}}
```

Sent after the answer, at most once per answer, only when the role is not known yet
and the question was not clearly a lawyer's.

**Where the server keeps its own lawyer list (`LAWYER_DIRECTORY=db`), the AI backend
stores the answer.** Follow "Saving answers and the lawyer's form" below instead of
steps 2 and 3 here: send the access token with every request, save the tap with
`PUT /pyapi/lawyer-reco/role`, and leave `user_role` out. `data` then also has
`if_lawyer`: the question to show right after "Yes, I'm a lawyer". Without a valid
token no question is sent, because the answer could not be saved.

1. Show the question with the two options. There is no Skip: the user has to pick
   one, so keep the message box disabled until they do.
2. On tap, save the option's `value` on the **user's platform profile**. The AI
   backend does not store it.
3. From then on send `user_role` (`"lawyer"` or `"non_lawyer"`) with **every**
   request: a JSON field on `/search/stream`, a form field on `/chat`. While it is
   sent, the question never comes. If it is left out, the user is asked again.
4. A replayed background run repeats its stored events. If the profile already has
   an answer, ignore the event.

`guess`, `confidence` and `signals` are for logging. Never save `guess` as the answer.

When the message is about a case of the person's own, `data` also has
`if_non_lawyer`: the card described next. If the user taps "No", show it straight
away. If they tap "Yes, I'm a lawyer", drop it.

### `lawyer_offer` — recommend a lawyer?
```json
{"type": "lawyer_offer", "data": {
  "question": "Do you want us to recommend a lawyer for your case?",
  "options": [
    {"value": "yes", "label": "Yes, recommend a lawyer"},
    {"value": "no", "label": "No, thanks"}
  ],
  "case_type": {
    "label": "What is your case about?",
    "options": [
      {"value": "criminal", "label": "Criminal (police, FIR, arrest, bail)"},
      {"value": "family", "label": "Marriage and family (divorce, maintenance, child custody)"}
    ],
    "suggested": "family"
  },
  "pin_code": {
    "label": "Your pin code",
    "help": "We will recommend lawyers for this type of case based on your location. ...",
    "pattern": "^[1-9][0-9]{5}$",
    "error": "Enter a 6-digit pin code.",
    "from_profile": {
      "help": "We will recommend lawyers for this type of case based on your location.",
      "label": "Pin code on your profile",
      "question": "Is your case in this area?",
      "options": [
        {"value": "yes", "label": "Yes"},
        {"value": "no", "label": "No, it is in another area"}
      ],
      "other_label": "Pin code of the area where your case is",
      "error": "Choose Yes or No."
    }
  },
  "submit_label": "Find lawyers"
}}
```

Sent after the answer when the request carried `user_role: "non_lawyer"` and the
chat is about a case of the person's own, not a general question. The same object
comes inside `role_question` as `if_non_lawyer` when the role is asked in the same
turn. (`case_type.options` is shortened above; show all that are sent.)

1. Show `question` with Yes and No.
2. On Yes, show the case type dropdown with `suggested` already selected. `null`
   means unclear: select nothing and let the user choose. Their choice is what
   counts, not the suggestion.
3. Below it, ask where the case is.
   - **The profile has a pin code:** show the texts in `pin_code.from_profile`: the
     profile's pin code, then "Is your case in this area?". On Yes, use that pin
     code. On No, show an empty box labelled `other_label`.
   - **The profile has none:** show `pin_code.help` and an empty box labelled
     `pin_code.label`. Save what the user enters on their **platform profile**, so
     next time they only confirm it. The AI backend does not store it.

   Check a typed pin code against `pattern`. A pin code typed after No is where the
   case is, not where the user lives: never save it over the one on the profile.
4. On No, or once the form has been sent, do not show the card again in this chat,
   even if the event comes with a later answer.

5. On submit, ask for the lawyers:

```
POST /pyapi/lawyers/recommend        (JSON, same X-API-Key as the other calls)
{"case_type": "family", "pin_code": "411001"}
```
```json
{
  "mock": true,
  "case_type": "family",
  "case_type_label": "Marriage and family (divorce, maintenance, child custody)",
  "lawyers": [
    {"id": "sample-002", "name": "Adv. Meera (Sample)", "profile_url": null, "city": "Pune",
     "practice_areas": ["Marriage and family (divorce, maintenance, child custody)"],
     "languages": ["English", "Hindi", "Marathi"], "years_experience": 17,
     "bar_council": null, "enrolled_since": null, "top_cases": [],
     "phone": "+910000000000", "email": "sample-002@example.com", "photo": null,
     "nearness": "nearby", "nearness_label": "Near you"}
  ],
  "message": null
}
```

Up to 5 lawyers, nearest first. Lawyers equally near take turns from day to day:
show them in the order sent, and add no rating, ranking or "top lawyer" label
(Bar Council rules). When nobody matches,
`lawyers` is empty and `message` is the text to show. `422` means the case type or
pin code is not valid, `503` that no lawyer list is connected.

With `LAWYER_DIRECTORY=mock` the lawyers are invented (`mock: true`, names ending in
"(Sample)"): never show such a reply to real users. With `LAWYER_DIRECTORY=db` they
are lawyers our team approved (`mock: false`), the access token is required, and
`"own_area": true` in the request keeps the pin code for next time (send it only when
the person lives there, not when just the case is there). One person can search 30
times an hour (then 429), because the replies carry phone numbers.

`photo` is a `data:image/jpeg;base64,...` address, at most 400 pixels a side, ready for
`<img src>`; `null` when the lawyer gave none (show initials). Show `phone` and `email`
as plain contact details. Do not save the reply or send it to analytics tools.

### Saving answers and the lawyer's form (`LAWYER_DIRECTORY=db`)

All under `/pyapi/lawyer-reco`, with `X-API-Key` and `Authorization: Bearer <access
token>`. Send the same `Authorization` header with `/search/stream` and `/chat`,
with and without files. The user is whoever the token says; no user id is accepted.

| Call | Body | Use |
|---|---|---|
| `GET /meta` | | choices for the dropdowns, consent text and its `version`, code and photo limits |
| `GET /me` | | everything saved about this user; `login_email` is only for pre-filling |
| `PUT /role` | `{"role": "lawyer"}` | the answer to `role_question`, or a later correction |
| `PUT /listing-answer` | `{"answer": "yes"}` | "Do you want to be listed?"; a later `no` takes the lawyer off the list |
| `PUT /contact` | `{"name", "email", "phone"}` | Indian mobile numbers; a changed email or phone must be confirmed again |
| `POST /codes` | `{"channel": "email"}` or `"sms"` | sends a 6-digit code, valid 5 minutes |
| `POST /codes/check` | `{"channel", "code"}` | confirms the email or phone |
| `PUT /listing` | see below | the lawyer's form |
| `PUT /listing/id-card` | form field `file` | JPG, PNG or PDF, up to 5 MB |
| `PUT /listing/photo` | form field `file` | optional photo users will see: JPG or PNG, up to 5 MB |
| `DELETE /listing/photo` | | takes the photo down; the lawyer stays listed |
| `POST /listing/submit` | | sends it to our team |
| `DELETE /me` | | deletes everything saved about this user |

```json
{"bar_council": "maharashtra_goa", "enrolment_number": "MAH/1234/2012", "enrolment_year": 2012,
 "case_types": ["family", "property"], "languages": ["en", "mr"],
 "top_cases": [{"title": "Asha Devi v. State of Maharashtra", "court": "Bombay High Court",
                "case_number": "WP 1234/2019", "year": 2019}],
 "office_pin_code": "411001", "office_city": "Pune",
 "consent": true, "consent_version": "<version from /meta>"}
```

`top_cases` is optional: up to 5, all four fields needed for each. Show the hint from
`/meta` (`top_cases.hint`) above it. In the list of recommended lawyers `top_cases` is
empty unless the server shows past cases (off for now); show the block only when it
has entries, and never add "won" or a success rate.

Every `PUT`, `/codes/check` and `/listing/submit` answers with the same object as
`GET /me`, so redraw from it. Order for a lawyer: role, listing answer, contact, both
codes, form, ID card, photo (optional), submit. Tell the lawyer next to the phone and
email fields that users will see them. `listing.status` is `draft`, `waiting` (our team is
checking), `approved`, `rejected` (show `listing.reason`) or `withdrawn`. Warn before
saving a change to the name, phone, email or Bar Council details of a listed lawyer, or
a new photo or a new or changed past case:
it takes them off the list until our team has checked again.

Errors carry `detail.code`:

| HTTP | `detail.code` | Show or do |
|---|---|---|
| 401 | `token_missing`, `token_invalid`, `token_expired` | refresh the token and try again |
| 403 | `user_blocked` | the account is blocked |
| 409 | `not_complete` | `detail.missing` lists what is left: `contact`, `email_code`, `sms_code`, `listing`, `id_card` |
| 409 | `enrolment_already_listed` | this enrolment number is already listed; contact support |
| 409 | `role_not_answered`, `not_a_lawyer`, `contact_missing`, `listing_missing`, `already_confirmed`, `already_approved` | reload `GET /me` and redraw |
| 413, 422 | `file_too_large`, `file_type` | the file is too big or of a type not accepted here (`detail.types`) |
| 422 | `wrong_code` | wrong code, `detail.tries_left` left |
| 422 | `code_expired`, `too_many_tries` | ask for a new code |
| 422 | `address_refused` | the email address does not exist |
| 422 | `validation_error` | `detail.fields` names the field and the reason |
| 429 | `wait_before_resend`, `too_many_codes` | try again after `detail.retry_after` seconds |
| 503 | `code_not_sent`, `codes_paused`, `auth_unavailable` | try again later |

### `done` — stream ended
```json
{
  "type": "done",
  "agents_used": ["Drafting"],
  "total_tokens": 2340,
  "thread_id": "8f3d1a2b-...",
  "conversation_turn": 3,
  "query_rewritten": false,
  "effective_query": null,
  "has_draft_continuation": false,
  "cached": false
}
```

Close the progress indicator. If `has_draft_continuation: true`, show the
retry button.

### `error` — failure mid-stream
```json
{"type": "error", "data": "Request timed out. Please try a simpler query."}
```

Show an error bubble. Stream is done.

---

## Typical Event Sequence (Happy Path)

```
1.  thread_id                                     (save this)
2.  integration_status (provider=google, urls=[...])   if URL in query
3.  integration_content (provider=google, title="...")  if connected
4.  progress... status... progress... status...   (periodic)
5.  context (query_rewritten=false, history_turns=1)
6.  status (agent=orchestrator_plan)
7.  agents_planned (agents=["Drafting"])
8.  drafting_progress (section=1, total=5)
9.  token token token... token                     (streaming)
10. drafting_progress (section=2, total=5)
11. ... more tokens + progress ...
12. response (content="# Policy\n\n...")
13. sources (data=[...])
14. followup_suggestions (data=["...", "...", "..."])
15. done
```

## Typical Event Sequence (OAuth needed)

```
1.  thread_id
2.  integration_status (provider=google, urls=["..."])
3.  integration_auth (auth_url="https://accounts.google.com/o/oauth2/...")
4.  status... progress...   (agent continues without content)
5.  response ("I can help with that. I see you wanted to reference a doc — please connect Google first.")
6.  followup_suggestions
7.  done
```

After OAuth completes → call `/pyapiv2/integration/poll` → then re-send the
original query.

---

## Companion Endpoint — `/pyapiv2/integration/poll`

Called **after** the OAuth popup closes to fetch the content.

```http
GET /pyapiv2/integration/poll?provider=google&url=<encoded_original_url>&token=<JWT>
X-API-Key: <api-key>
```

**Returns JSON (not SSE):**

```json
{
  "connected": true,
  "extracted": true,
  "provider": "google",
  "user": "user@gmail.com",
  "title": "Pricing Document",
  "content": "Pricing Plans\n\n1. Basic...",
  "word_count": 1250,
  "metadata": {"created": "...", "modified": "...", "owner": "..."}
}
```

Or if OAuth didn't complete:
```json
{"connected": false, "provider": "google", "message": "Google is not connected. Please try again."}
```

Or connected but can't read the doc (sharing settings):
```json
{
  "connected": true,
  "extracted": false,
  "provider": "google",
  "user": "user@gmail.com",
  "message": "Connected as user@gmail.com, but failed to extract content."
}
```

---

## Full Frontend Implementation Example

```javascript
async function sendChat(query, threadId, jwt) {
  const body = {
    Promptquery: query,
    globalThreadId: threadId || undefined,
    integration_token: jwt || undefined,
  };

  const response = await fetch("https://tool.lawttorney.com/pyapiv2/search/stream", {
    method: "POST",
    headers: {
      "X-API-Key": API_KEY,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });

  if (!response.ok) throw new Error(`HTTP ${response.status}`);

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split("\n\n");
    buffer = lines.pop();

    for (const line of lines) {
      if (!line.startsWith("data: ")) continue;
      const event = JSON.parse(line.slice(6));
      handleEvent(event);
    }
  }
}

function handleEvent(event) {
  switch (event.type) {
    case "thread_id":
      currentThreadId = event.data;
      break;

    case "integration_status":
      showStatus(`${event.provider} detected for ${event.urls.length} url(s)`);
      break;

    case "integration_auth":
      showConnectButton(event.provider, event.auth_url);
      break;

    case "integration_content":
      showSuccess(`Extracted ${event.title} (${event.word_count} words)`);
      break;

    case "integration_error":
      showError(event.message);
      break;

    case "status":
      updateProgressRow(event.agent, event.message);
      break;

    case "agents_planned":
      showAgentChips(event.agents);
      break;

    case "drafting_progress":
      // status is one of "in_progress" | "completed" | "failed"
      // char_count present when status="completed"; error when status="failed"
      showDraftProgress(event.section, event.total, event.title, event.status);
      break;

    case "token":
      appendToCurrentResponse(event.content);
      break;

    case "response":
      setFinalResponse(event.content);
      break;

    case "sources":
      renderCitations(event.data);
      break;

    case "followup_suggestions":
      renderFollowupChips(event.data);
      break;

    case "done":
      onStreamComplete(event);
      break;

    case "error":
      showError(event.data);
      break;
  }
}

async function onConnectClick(provider, authUrl, originalQuery, originalUrl) {
  const popup = window.open(authUrl, "oauth", "width=500,height=600");

  // Poll for popup close
  await waitForPopupClose(popup);

  // Fetch the extracted content
  const resp = await fetch(
    `https://tool.lawttorney.com/pyapiv2/integration/poll?` +
    `provider=${provider}&url=${encodeURIComponent(originalUrl)}` +
    `&token=${userJwt}`,
    { headers: { "X-API-Key": API_KEY } }
  );
  const result = await resp.json();

  if (result.extracted) {
    // Re-send the original query, which will now extract content inline
    sendChat(originalQuery, currentThreadId, userJwt);
  } else {
    showError(result.message);
  }
}
```

---

## Error Handling

| Situation | Response |
|-----------|----------|
| Missing `X-API-Key` | HTTP 401 `{"detail": "Invalid or missing API key"}` |
| `Promptquery` empty or > 200000 chars | HTTP 422 with validation error |
| Invalid JSON | HTTP 422 |
| Backend timeout (300s) | `{type: "error", data: "Request timed out..."}` event, stream closes |
| FSD Chat Service down | `integration_error` event, agent continues without content |
| Unexpected server error | `{type: "error", data: "<message>"}` event |

---

## Rate Limits

- **200 requests per minute per API key** (configurable server-side via `RATE_LIMIT_PER_MINUTE`)
- Returns HTTP 429 when exceeded with a `Retry-After` header

---

## Caching

- **First-turn queries are cached** for 1 hour (no `globalThreadId` in request)
- Follow-up turns (with `globalThreadId`) are never cached
- **Queries with `integration_token` that extract content are NOT cached**
  (doc content may change)
- When a cache hit happens, you'll see `status`: "Returning cached response..." and `done.cached: true`
- Cached responses still emit `sources` and `followup_suggestions` events

---

## Recommended Integration Checklist

- [ ] Always send `X-API-Key` header
- [ ] Always pass `integration_token` (the user's JWT) once logged in
- [ ] Save `thread_id` from first event, pass as `globalThreadId` on follow-ups
- [ ] Handle all integration events (`integration_status`, `integration_auth`, `integration_content`, `integration_error`)
- [ ] Open OAuth in a popup, not the same tab
- [ ] After popup closes, call `/pyapiv2/integration/poll`, then re-send original query
- [ ] Show `followup_suggestions` as clickable chips
- [ ] Render `sources` as a citation panel
- [ ] Handle `draft_incomplete` with a retry button to `/continue_draft`
- [ ] Show an error state for `error` events and close the stream

---

## Test Credentials (for FSD dev)

- **API key** (for `X-API-Key`): shared privately — same one used in production backend
- **JWT source** (for `integration_token`): `POST https://test.lawttorney.com/v2/api/user/auths/login` with FSD-provided credentials

---

## Current Known Blockers (on FSD's side)

1. `/v2/api/chats/integration/status` returns HTTP 500 (UserId undefined in DB).
   Our client auto-falls back to per-provider status calls, so user-invisible —
   but please fix.
2. `/v2/api/chats/google` returns an OAuth URL with
   `redirect_uri=https://lawttorney.ai/api/google/google/callback` — doubled
   path + wrong domain → Google returns `Error 400: redirect_uri_mismatch`.
   **This blocks all content extraction end-to-end.**
