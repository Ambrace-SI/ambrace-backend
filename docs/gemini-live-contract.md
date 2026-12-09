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
- Affective dialog is not supported and proactive audio is always on in Gemini 4 Live (sending `proactive_audio: false` is an error). Ambrace sets neither; `proactivity` is locked as absent in the token.
- `conclude_viva` is `BLOCKING` because Gemini Live defaults to non-blocking function calls. This preserves the required order: Gemini speaks the final summary, then invokes the tool. Ambrace's client sends the result to its own backend and finishes after audio playback; it does not send a Gemini function response.
- Text input uses a structured `user` content turn with `turnComplete: true`.
- The backend owns the examiner's voice and language: every token uses the voice `en-in-tutor-3` (Indian English, from `GET /v1beta/voices`) with `speech_config.language_code` `en-IN`. A client's `voice_name` is ignored, so web and mobile need no release to change it. The examiner speaks English only for now.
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
