# Gemini Live contract

## Tested contract

- Date: 2026-09-26 (`gemini-3.8-live`); model switched on 2026-12-05 (AMBRACE-93)
- Model: `gemini-4-live`
- Live API version: `v1beta`
- JavaScript SDK: `@google/genai` 2.24.0
- Python SDK: `google-genai` 2.25.0

## Architecture

The backend provisions a constrained ephemeral token. The browser receives the token and connects directly to Gemini Live. The permanent Google API key stays backend-only.

## Compatibility decisions

- Gemini 4 Live is a drop-in replacement for 3.8 Live: same token pricing, same `v1beta` Live API and ephemeral-token constraints. Google's migration note is to change the model name and leave `thinking_level` unset (the fast default, `MINIMAL`); Ambrace does both.
- No `thinking_level` is set. With `LOW`, `MEDIUM` or `HIGH`, Gemini 4 Live allows only `NON_BLOCKING` function calls, which would break the conclusion order below.
- Affective dialog is not supported and proactive audio is always on in Gemini 4 Live (sending `proactive_audio: false` is an error). Ambrace sets neither; `proactivity` is locked as absent in the token. Proactive audio is what lets the examiner stay silent: a thinking sound ("hmm", "umm", "matlab...") followed by a pause ends a turn under server VAD, and the prompt tells the model to say nothing on such a turn rather than hint or say "take your time" (AMBRACE-122). The VAD profile is unchanged, so QA can attribute the result to the prompt; raising `silence_duration_ms` from 700 to 800 ms (Google's default, top of its 500-800 ms range) is the next lever if students are still cut off.
- `conclude_viva` is `BLOCKING` because Gemini Live defaults to non-blocking function calls. This preserves the required order: Gemini speaks the final summary, then invokes the tool. Ambrace's client sends the result to its own backend and finishes after audio playback; it does not send a Gemini function response.
- Text input uses a structured `user` content turn with `turnComplete: true`.
- The backend owns the examiner's voice and language (AMBRACE-122). `POST /viva/start` and `POST /groups/{id}/assignments/{id}/start` take an optional `language`, one of the mobile language menu's codes: `en` (default), `hi` or `hinglish`; anything else is a 422. The code picks the token's voice and `speech_config.language_code` (`app/services/gemini_live_config.py`): `en-in-tutor-3` / `en-IN` for `en` and `hinglish` (Google lists that voice as an Indian English tutor who speaks Hinglish), `hi-in-tutor-9` / `hi-IN` for `hi`. Voice IDs come from `GET /v1beta/voices?languageCode=...`. Both sit inside the locked `generationConfig`; a client's `voice_name` is ignored.
- `language_code` only conditions pronunciation; the model still understands other languages, which is what lets a student code-switch. Google documents no "auto" or multi-language code and says to restrict spoken languages in the system instruction. The prompt has one fixed language rule (a Language paragraph in General guidelines for allowed languages and code-switching, if-this-then-that examples in Guardrails, and Google's "respond unmistakably" wording at the end); the chosen code is session data (`language` in the session context), not prompt text.
- No mid-viva language setting: the chosen language only sets the opening language and the token's voice. After that the examiner follows whatever the student speaks (English, Hindi or Hinglish, including a spoken request to switch), so there is no endpoint for it. Changing the system instruction mid-session is not possible anyway: Live refuses a `contextUpdate` with 1008 "context_update cannot change `system_instruction` because the auth token locks it".
- Verified live on 2026-12-14: each language started as chosen; asked for Tamil, it said it can talk in English, Hindi or Hinglish and continued.
- The session context carries `syllabus`: `subject`, `track` and `chapters`, each with its `chapter` name and `topics` (empty means the whole chapter). It is the plan drawn by `app/curriculum/planner.py`, at most about half of `question_budget.min` ideas.
- The session context carries `question_budget` (`min`, `max`): 6 to 8 per 5 minutes, scaled to `VIVA_SESSION_DURATION_MINUTES` (`question_budget()` in `app/services/assessment_prompt.py`). The model has no clock, so the client's timer ends the viva: at 0:00 it sends "Application control: Conclude the viva now…"; the system instruction defines the closing turn, then `conclude_viva`.
- AUDIO responses, input/output transcription, and session resumption stay in the backend token constraints.

## Verification

### Token provisioning recovery (2026-10-06)

Token provisioning has an 18-second overall budget, an 8-second HTTP timeout,
and at most two attempts separated by 250–750 ms of jitter. Client cleanup is
bounded to another two seconds, leaving time for the subsequent DynamoDB write
within the 30-second Lambda runtime. The HTTP timeout bounds individual network
operations; the overall budget bounds the complete provisioning operation.

The service owns retries explicitly; SDK retries are disabled. Temporary network
failures and provider responses 408/429/500/502/503/504 are retryable. Invalid
requests and credentials are not retried. Exhausted transient failures return
HTTP 503 with sanitized diagnostics. Request cancellation closes the client
without retrying.

A disconnected token-creation POST may have already minted an unused credential.
Each attempt builds fresh deadlines; only the successfully returned credential
is exposed. Provisioning retries never repeat the session persistence operation.

DEV verification minted an ephemeral credential, connected directly to Live with
the constrained configuration, and received audio. This verifies compatibility;
it does not identify which network participant caused an earlier disconnect.

### Earlier verification

- Backend Gemini service tests: 4 passed. Full backend suite: 24 passed; 6 packaging tests require the Lambda ZIP artifact.
- Webapp tests: 17 passed; TypeScript and production build passed. Repository lint still reports existing errors outside modified files.
- Developer manually verified: start viva → token → direct Live connection → voice conversation → `conclude_viva` → session completion.
