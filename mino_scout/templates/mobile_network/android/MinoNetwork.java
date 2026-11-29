package io.mino.network;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import okhttp3.Call;
import okhttp3.Interceptor;
import okhttp3.MediaType;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okio.Buffer;
import okio.BufferedSink;
import okio.BufferedSource;
import okio.ForwardingSink;
import okio.ForwardingSource;
import okio.Okio;
import org.json.JSONArray;
import org.json.JSONObject;

/** Test-build-only OkHttp transport instrumentation; no certificates or response mutation. */
public final class MinoNetwork implements Interceptor, AutoCloseable {
    private static final int BODY_LIMIT = 131072;
    private static final int LOG_LIMIT = 524288;
    private final File root;
    private final String applicationId;
    private final String build;
    private final String generation = UUID.randomUUID().toString();
    private String ignoredId = "";
    private long ignoredLease = -1;
    private final ScheduledExecutorService poller;
    private final ArrayDeque<JSONObject> events = new ArrayDeque<>();
    private volatile Settings settings = Settings.disabled();
    private long sequence = 0;
    private int eventBytes = 0;
    private volatile boolean closed = false;
    private volatile String error = "";

    public MinoNetwork(File directory, String applicationId, String build, boolean testBuild) throws IOException {
        if (!testBuild) throw new IOException("mino_network_requires_test_build");
        if (applicationId == null || !applicationId.matches("[A-Za-z0-9_.-]{1,200}") || build == null || build.length() > 200)
            throw new IOException("mino_network_identity_invalid");
        this.root = directory;
        this.applicationId = applicationId;
        this.build = build;
        if (!root.isDirectory() && !root.mkdirs()) throw new IOException("mino_network_directory_unavailable");
        poller = Executors.newSingleThreadScheduledExecutor(task -> {
            Thread thread = new Thread(task, "mino-network-control"); thread.setDaemon(true); return thread;
        });
        File previous = new File(root, "control.json");
        if (previous.isFile()) {
            try { JSONObject old = parse(read(previous, 65536)); ignoredId = old.optString("control_id"); ignoredLease = old.optLong("lease_seq", -1); }
            catch (IOException ignored) { }
        }
        write(new File(root, "events.jsonl"), new byte[0]);
        tick();
        poller.scheduleWithFixedDelay(this::tick, 100, 100, TimeUnit.MILLISECONDS);
    }

    private static JSONObject object() { return new JSONObject(); }
    private static JSONObject put(JSONObject value, String key, Object item) {
        try { value.put(key, item == null ? JSONObject.NULL : item); return value; }
        catch (Exception ignored) { throw new IllegalArgumentException("mino_network_json_invalid"); }
    }
    private static JSONObject parse(byte[] bytes) throws IOException {
        try { return new JSONObject(new String(bytes, StandardCharsets.UTF_8)); }
        catch (Exception ignored) { throw new IOException("mino_network_control_invalid"); }
    }
    private static byte[] read(File file, int limit) throws IOException {
        try (FileInputStream stream = new FileInputStream(file); ByteArrayOutputStream output = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192]; int n;
            while ((n = stream.read(buffer)) != -1) {
                if (output.size() + n > limit) throw new IOException("mino_network_file_too_large");
                output.write(buffer, 0, n);
            }
            return output.toByteArray();
        }
    }
    private static void write(File file, byte[] bytes) throws IOException {
        File temporary = new File(file.getParentFile(), file.getName() + ".tmp");
        try (FileOutputStream stream = new FileOutputStream(temporary)) { stream.write(bytes); stream.getFD().sync(); }
        if (!temporary.renameTo(file)) throw new IOException("mino_network_atomic_write_failed");
    }
    private synchronized void tick() {
        if (closed) return;
        try {
            File control = new File(root, "control.json");
            if (control.isFile()) {
                JSONObject value = parse(read(control, 65536));
                if (!"mobile_network_control.v1".equals(value.optString("contract")) || !applicationId.equals(value.optString("application_id")))
                    throw new IOException("mino_network_control_scope_invalid");
                String id = value.optString("control_id"); long lease = value.optLong("lease_seq", -1);
                if (!id.matches("[A-Za-z0-9_-]{1,100}") || lease < 0) throw new IOException("mino_network_control_identity_invalid");
                if ((!id.equals(ignoredId) || lease != ignoredLease) && (!id.equals(settings.id) || lease != settings.lease)) {
                    settings = new Settings(value); error = "";
                }
            }
            if (settings.active && System.nanoTime() > settings.deadline) {
                settings.active = false;
                emit(settings, put(object(), "kind", "lease_expired"));
            }
        } catch (Exception exception) {
            settings.active = false; error = "mino_network_control_invalid";
        }
        try { write(new File(root, "status.json"), status().toString().getBytes(StandardCharsets.UTF_8)); }
        catch (IOException ignored) { error = "mino_network_status_write_failed"; }
    }
    private JSONObject status() {
        Settings current = settings;
        JSONObject value = put(object(), "contract", "mobile_network_status.v1");
        put(value, "backend", "okhttp.v1"); put(value, "generation", generation); put(value, "application_id", applicationId); put(value, "build", build);
        put(value, "control_id", current.id); put(value, "session_id", current.session); put(value, "challenge", current.challenge);
        put(value, "lease_seq", current.lease); put(value, "active", current.active); put(value, "conditions", current.conditions());
        put(value, "error", error); put(value, "last_seq", sequence); put(value, "scope", "instrumented_okhttp_client");
        return value;
    }
    private synchronized void emit(Settings scope, JSONObject value) {
        if (scope.id.isEmpty()) return;
        put(value, "contract", "mobile_network_event.v1"); put(value, "generation", generation); put(value, "seq", ++sequence);
        put(value, "control_id", scope.id); put(value, "session_id", scope.session); put(value, "challenge", scope.challenge);
        put(value, "application_id", applicationId); put(value, "build", build); put(value, "conditions", scope.conditions());
        int size = value.toString().getBytes(StandardCharsets.UTF_8).length + 1;
        if (size > 32768) { error = "mino_network_event_too_large"; return; }
        events.addLast(value); eventBytes += size;
        while (eventBytes > LOG_LIMIT && !events.isEmpty()) eventBytes -= events.removeFirst().toString().getBytes(StandardCharsets.UTF_8).length + 1;
        try {
            ByteArrayOutputStream output = new ByteArrayOutputStream();
            for (JSONObject event : events) { output.write(event.toString().getBytes(StandardCharsets.UTF_8)); output.write('\n'); }
            write(new File(root, "events.jsonl"), output.toByteArray());
        } catch (IOException ignored) { error = "mino_network_event_write_failed"; }
    }
    private boolean live(Settings scope) { Settings now = settings; return now.active && now.id.equals(scope.id) && System.nanoTime() <= now.deadline; }
    private void pause(Settings scope, Call call, long nanos) throws IOException {
        long until = System.nanoTime() + nanos;
        while (live(scope) && System.nanoTime() < until) {
            if (call.isCanceled()) throw new IOException("mino_network_cancelled");
            try { TimeUnit.NANOSECONDS.sleep(Math.min(until - System.nanoTime(), 10000000L)); }
            catch (InterruptedException exception) { Thread.currentThread().interrupt(); throw new IOException("mino_network_cancelled"); }
        }
    }
    private final class Pacer {
        final Settings scope; final Call call; final long rate; final long start = System.nanoTime(); long bytes = 0;
        Pacer(Settings scope, Call call, long rate) { this.scope = scope; this.call = call; this.rate = rate; }
        void add(long count) throws IOException {
            bytes += count;
            if (rate > 0) pause(scope, call, Math.max(0, (long)((double) bytes / rate * 1000000000L) - (System.nanoTime() - start)));
        }
    }
    private static final class Settings {
        final String id, session, challenge; final long lease, deadline, latency, download, upload;
        final boolean offline; final List<String> fields; volatile boolean active;
        Settings(JSONObject value) throws IOException {
            id = value.optString("control_id"); session = value.optString("session_id"); challenge = value.optString("challenge");
            lease = value.optLong("lease_seq", -1); long ttl = value.optLong("lease_ms", 0);
            JSONObject conditions = value.optJSONObject("conditions");
            latency = conditions == null ? 0 : conditions.optLong("latency_ms", -1);
            download = conditions == null ? 0 : conditions.optLong("download_bps", -1);
            upload = conditions == null ? 0 : conditions.optLong("upload_bps", -1);
            offline = conditions != null && conditions.optBoolean("offline", false);
            if (ttl < 1000 || ttl > 10000 || latency < 0 || latency > 30000 || download < 0 || upload < 0 || download > 1000000000 || upload > 1000000000
                    || !session.matches("[A-Za-z0-9_.:-]{1,200}") || !challenge.matches("[a-f0-9]{64}"))
                throw new IOException("mino_network_conditions_invalid");
            deadline = System.nanoTime() + ttl * 1000000L; active = !value.optBoolean("disabled", false);
            fields = new ArrayList<>(); JSONArray rows = value.optJSONArray("capture_fields");
            if (rows != null) {
                if (rows.length() > 32) throw new IOException("mino_network_capture_fields_invalid");
                for (int index = 0; index < rows.length(); index++) {
                    String field = rows.optString(index);
                    if (field.length() > 256 || !field.matches("[A-Za-z0-9_.-]+") || field.toLowerCase().matches(".*(password|passwd|secret|token|cookie|authorization|otp).*"))
                        throw new IOException("mino_network_capture_fields_invalid");
                    fields.add(field);
                }
            }
        }
        private Settings() { id = session = challenge = ""; lease = -1; deadline = latency = download = upload = 0; offline = active = false; fields = new ArrayList<>(); }
        static Settings disabled() { return new Settings(); }
        JSONObject conditions() {
            JSONObject value = object(); put(value, "offline", active && offline); put(value, "latency_ms", active ? latency : 0);
            put(value, "download_bps", active ? download : 0); put(value, "upload_bps", active ? upload : 0); return value;
        }
    }
    private static MessageDigest sha() { try { return MessageDigest.getInstance("SHA-256"); } catch (Exception exception) { throw new IllegalStateException(exception); } }
    private static String hex(byte[] bytes) { StringBuilder output = new StringBuilder(); for (byte b : bytes) output.append(String.format("%02x", b & 255)); return output.toString(); }
    private static Object field(JSONObject body, String path) {
        Object value = body;
        for (String key : path.split("\\.")) {
            if (value instanceof JSONObject) value = ((JSONObject) value).opt(key);
            else if (value instanceof JSONArray && key.matches("[0-9]{1,8}")) value = ((JSONArray) value).opt(Integer.parseInt(key));
            else return null;
            if (value == null) return null;
        }
        return value;
    }
    private static Object safe(Object value, int depth) {
        if (depth > 6) throw new IllegalArgumentException("mino_network_field_incomplete");
        if (value instanceof JSONObject) {
            JSONObject result = object(); java.util.Iterator<String> keys = ((JSONObject)value).keys(); int count = 0;
            while (keys.hasNext()) {
                if (count++ >= 50) throw new IllegalArgumentException("mino_network_field_incomplete");
                String key = keys.next();
                put(result, key, safeSecret(key, ((JSONObject)value).opt(key), depth + 1));
            }
            return result;
        }
        if (value instanceof JSONArray) { if (((JSONArray)value).length() > 50) throw new IllegalArgumentException("mino_network_field_incomplete"); JSONArray result = new JSONArray(); for (int i = 0; i < Math.min(50, ((JSONArray)value).length()); i++) result.put(safe(((JSONArray)value).opt(i), depth + 1)); return result; }
        if (value instanceof String && ((String)value).length() > 2048) throw new IllegalArgumentException("mino_network_field_incomplete");
        return value;
    }
    private static Object safeSecret(String key, Object value, int depth) {
        if (key.toLowerCase().matches(".*(password|passwd|secret|token|cookie|authorization|otp).*")) throw new IllegalArgumentException("mino_network_field_private");
        return safe(value, depth);
    }
    @Override public Response intercept(Chain chain) throws IOException {
        Settings scope = settings;
        if (!live(scope)) return chain.proceed(chain.request());
        Request original = chain.request(); Call call = chain.call(); String requestId = UUID.randomUUID().toString(); long began = System.nanoTime();
        JSONObject identity = object(); put(identity, "request_id", requestId); put(identity, "method", original.method());
        put(identity, "path", original.url().encodedPath()); put(identity, "host", original.url().host());
        emit(scope, put(parse(identity.toString().getBytes(StandardCharsets.UTF_8)), "kind", "request_started"));
        final java.util.concurrent.atomic.AtomicLong uploaded = new java.util.concurrent.atomic.AtomicLong();
        Request request = original;
        if (original.body() != null && !original.body().isDuplex()) {
            final RequestBody body = original.body();
            request = original.newBuilder().method(original.method(), new RequestBody() {
                @Override public MediaType contentType() { return body.contentType(); }
                @Override public long contentLength() throws IOException { return body.contentLength(); }
                @Override public boolean isOneShot() { return body.isOneShot(); }
                @Override public boolean isDuplex() { return body.isDuplex(); }
                @Override public void writeTo(BufferedSink sink) throws IOException {
                    Pacer pacer = new Pacer(scope, call, scope.upload);
                    BufferedSink paced = Okio.buffer(new ForwardingSink(sink) {
                        @Override public void write(Buffer source, long count) throws IOException {
                            while (count > 0) { long chunk = Math.min(8192, count); pacer.add(chunk); super.write(source, chunk); uploaded.addAndGet(chunk); count -= chunk; }
                        }
                    });
                    body.writeTo(paced); paced.flush();
                }
            }).build();
        }
        try {
            if (scope.offline && live(scope)) throw new IOException("MINO_OFFLINE");
            if (original.body() != null && original.body().isDuplex() && scope.upload > 0)
                throw new IOException("MINO_DUPLEX_THROTTLE_UNSUPPORTED");
            pause(scope, call, scope.latency * 1000000L);
            Response response = chain.proceed(request);
            ResponseBody body = response.body();
            JSONObject header = parse(identity.toString().getBytes(StandardCharsets.UTF_8)); put(header, "kind", "response_headers");
            put(header, "status", response.code()); put(header, "control_active_at_end", live(scope)); put(header, "upload_bytes", uploaded.get()); put(header, "elapsed_ms", (System.nanoTime() - began) / 1000000L); emit(scope, header);
            if (body == null) return response;
            return response.newBuilder().body(new ResponseBody() {
                final ByteArrayOutputStream captured = new ByteArrayOutputStream(); final MessageDigest digest = sha();
                long bytes = 0; boolean finished = false; final Pacer pacer = new Pacer(scope, call, scope.download);
                final BufferedSource source = Okio.buffer(new ForwardingSource(body.source()) {
                    @Override public long read(Buffer sink, long count) throws IOException {
                        try {
                            long n = super.read(sink, Math.min(8192, count));
                            if (n == -1) { finish(true, ""); return n; }
                            Buffer copy = new Buffer(); sink.copyTo(copy, sink.size() - n, n); byte[] block = copy.readByteArray();
                            digest.update(block); bytes += n;
                            if (captured.size() < BODY_LIMIT) captured.write(block, 0, Math.min(block.length, BODY_LIMIT - captured.size()));
                            pacer.add(n); return n;
                        } catch (IOException exception) { finish(false, call.isCanceled() ? "cancelled" : "io_error"); throw exception; }
                    }
                    @Override public void close() throws IOException { try { super.close(); } finally { finish(false, "body_not_fully_consumed"); } }
                });
                synchronized void finish(boolean complete, String errorCode) {
                    if (finished) return; finished = true;
                    JSONObject result = object(); put(result, "request_id", requestId); put(result, "method", original.method());
                    put(result, "path", original.url().encodedPath()); put(result, "host", original.url().host()); put(result, "kind", "io_error".equals(errorCode) || "cancelled".equals(errorCode) ? "response_error" : "response_end");
                    put(result, "status", response.code()); put(result, "elapsed_ms", (System.nanoTime() - began) / 1000000L);
                    put(result, "download_bytes", bytes); put(result, "upload_bytes", uploaded.get()); put(result, "control_active_at_end", live(scope)); put(result, "error_code", errorCode);
                    JSONObject evidence = object(); boolean available = complete && bytes <= BODY_LIMIT;
                    put(evidence, "available", available); put(evidence, "truncated", !available); put(evidence, "size_bytes", bytes);
                    put(evidence, "sha256", hex(digest.digest())); put(evidence, "format", "unknown"); JSONObject fields = object();
                    if (available) {
                        try { JSONObject json = parse(captured.toByteArray()); put(evidence, "format", "json");
                            for (String path : scope.fields) { Object value = field(json, path); JSONObject observed = object();
                                put(observed, "found", value != null);
                                try { put(observed, "value", safe(value, 0)); put(observed, "available", true); }
                                catch (IllegalArgumentException ignored) { put(observed, "available", false); }
                                put(fields, path, observed); }
                        } catch (IOException ignored) { put(evidence, "format", "non_json"); }
                    }
                    put(evidence, "fields", fields); put(result, "body", evidence); emit(scope, result);
                }
                @Override public MediaType contentType() { return body.contentType(); }
                @Override public long contentLength() { return body.contentLength(); }
                @Override public BufferedSource source() { return source; }
            }).build();
        } catch (IOException exception) {
            JSONObject result = parse(identity.toString().getBytes(StandardCharsets.UTF_8)); put(result, "kind", "response_error");
            put(result, "status", 0); put(result, "control_active_at_end", live(scope)); put(result, "error_code", "MINO_OFFLINE".equals(exception.getMessage()) ? "offline" : call.isCanceled() ? "cancelled" : "io_error");
            put(result, "elapsed_ms", (System.nanoTime() - began) / 1000000L); emit(scope, result); throw exception;
        }
    }
    @Override public synchronized void close() {
        settings.active = false; closed = true; poller.shutdownNow();
        try { write(new File(root, "status.json"), status().toString().getBytes(StandardCharsets.UTF_8)); } catch (IOException ignored) { }
    }
}
