# Agent integration contract

These are test-build source assets, not a proxy or record/replay server. The agent reads the app's network source, exports the platform SDK, adds it to the test target, integrates the hooks below, builds, installs through Scout, and verifies an actual application request before authoring business assertions. No manual UI takeover or human-maintained asset is a fallback. A binary without accessible source/test-build instrumentation is an explicit integration blocker, not an assumed supported HTTPS target.

## Android

Add `io.mino.network.MinoNetwork` to the test source set, using the app's existing OkHttp/Okio dependency versions. Instantiate one SDK per app process with `new File(context.getFilesDir(), "mino-network")`, actual application ID, immutable build ID and the test-build flag. Add it as an **application interceptor** to the original OkHttp client builder. Preserve certificate pinning, trust managers, authenticators, retries and existing interceptors. Do not create a permissive replacement client. Scope is that instrumented client, not device radios or third-party clients.

## iOS

Add `MinoNetwork.swift` to the test target. Instantiate one SDK with `Documents/mino-network`, actual bundle ID, immutable build ID and the test-build flag. Keep the application's ORIGINAL URLSession configuration and authentication/pinning delegate; the SDK does not create another URLSession or forward through URLProtocol.

Before constructing a task, call `let networkRequest = try sdk.begin(request)` and submit `networkRequest.request` to that original session. Offline throws before a task is sent. Use `uploadTask(withStreamedRequest:)` when the returned request has a body stream. Keep the handle bound to the task ID until completion, not one global handle for concurrent tasks.

In the existing URLSessionDataDelegate: call `handle.headers(httpResponse)` before forwarding the response; `try handle.receive(data)` before forwarding each chunk; `handle.complete(error:)` exactly once in `didCompleteWithError`; and `handle.cancel()` when cancelling. On a replay-body request call `handle.newBodyStream()` only for a data-backed body. Caller-owned one-shot streams cannot be replayed by this SDK. Keep the original delegate's redirects, challenges, authentication, cache policy, response disposition, connectivity and retry decisions unchanged.

Completion-handler-only clients require agent refactoring to their original session's streaming delegate so upload/download pacing is real incremental delivery, not a sleep after a complete response. Do not advertise full-stream assertions without those hooks. Scope is instrumented URLSession client delivery/backpressure, not device radios or every application request.

## Evidence and lifecycle

`control.json` is exchanged over Scout's existing native device channel. SDK generation changes on process restart; old windows reject it, and startup never replays an unchanged previous control file. New control IDs and monotonically increasing lease sequences are acknowledged in `status.json`; the application expires an unrenewed lease within 10 seconds. SDKs never log headers, request bodies or query strings. Response logs contain hash/size and explicitly requested bounded JSON fields, not complete bodies. Incomplete fields are unavailable, never a fabricated match. Original application responses are not rewritten.

Scripts pre-register `app.network.expect_response(...)` or `expect_failure(...)`, perform the business action, then assert `response.expect.status/json_field/failure/latency/conditions`. Use `with app.network.conditions(offline=True, latency_ms=..., download_bps=..., upload_bps=...):` for scoped faults. Configuration ACK is not business evidence; conditions assertions check the actual request's duration, bytes and live lease. Failure evidence is sealed in the local execution record and therefore included in Allure/defect attachments. Finally restores the normal configuration; loss of the worker releases the SDK lease automatically. Missing restore proof retains resource isolation.
