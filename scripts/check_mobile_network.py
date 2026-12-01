"""Real OkHttp SDK + HTTP smoke on the host JVM; not Android/iOS device acceptance."""
from __future__ import annotations
import argparse
import http.server
import json
import zipfile
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_HARNESS = r'''
import io.mino.network.MinoNetwork;
import java.io.*;
import java.nio.charset.StandardCharsets;
import okhttp3.*;
import org.json.JSONObject;
public class Harness {
  public static void main(String[] args) throws Exception {
    try (MinoNetwork sdk = new MinoNetwork(new File(args[0]), "com.fixture", "build1", true)) {
      OkHttpClient client = new OkHttpClient.Builder().addInterceptor(sdk).retryOnConnectionFailure(false).build();
      System.out.println("READY"); System.out.flush();
      BufferedReader input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
      String line;
      while ((line = input.readLine()) != null && !line.equals("quit")) {
        try {
          String[] command = line.split(" ", 2);
          Request.Builder builder = new Request.Builder().url(command[1]);
          if (command[0].equals("post")) builder.post(RequestBody.create(new byte[32768], MediaType.parse("application/octet-stream")));
          try (Response response = client.newCall(builder.build()).execute()) {
            int bytes = response.body().bytes().length;
            System.out.println(new JSONObject().put("status", response.code()).put("bytes", bytes));
          }
        } catch (IOException exception) { System.out.println(new JSONObject().put("error", exception.getMessage())); }
        System.out.flush();
      }
      client.dispatcher().executorService().shutdownNow(); client.connectionPool().evictAll();
    }
  }
}
'''


_SWIFT_HARNESS = r'''
import Foundation

final class AppDelegate: NSObject, URLSessionDataDelegate, @unchecked Sendable {
    var handle: MinoNetwork.Request?
    var status = 0, bytes = 0
    var error: String?
    let completed = DispatchSemaphore(value: 0)
    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive response: URLResponse, completionHandler: @escaping @Sendable (URLSession.ResponseDisposition) -> Void) {
        if let response = response as? HTTPURLResponse { status = response.statusCode; handle?.headers(response) }
        completionHandler(.allow)
    }
    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        do { try handle?.receive(data); bytes += data.count }
        catch { self.error = String(describing: error); dataTask.cancel() }
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, needNewBodyStream completionHandler: @escaping @Sendable (InputStream?) -> Void) { completionHandler(handle?.newBodyStream()) }
    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        handle?.complete(error: error)
        if let error = error { self.error = String(describing: error) }
        completed.signal()
    }
}

@main struct Harness {
    static func main() throws {
        let sdk = try MinoNetwork(directory: URL(fileURLWithPath: CommandLine.arguments[1]), applicationID: "com.fixture", build: "build1", testBuild: true)
        let delegate = AppDelegate()
        let queue = OperationQueue(); queue.maxConcurrentOperationCount = 1
        // This is the app's original session/delegate; SDK creates no forwarding session or TLS bypass.
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpAdditionalHeaders = ["X-Original-App-Session": "retained"]
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: queue)
        print("READY"); fflush(stdout)
        while let command = readLine(), command != "quit" {
            let pieces = command.split(separator: " ", maxSplits: 1)
            guard pieces.count == 2, let url = URL(string: String(pieces[1])) else { fatalError("bad command") }
            var result: [String: Any]
            do {
                var request = URLRequest(url: url); request.timeoutInterval = 20
                if pieces[0] == "post" { request.httpMethod = "POST"; request.httpBody = Data(repeating: 0, count: 32768); request.setValue("application/octet-stream", forHTTPHeaderField: "Content-Type") }
                let handle = try sdk.begin(request)
                delegate.handle = handle; delegate.status = 0; delegate.bytes = 0; delegate.error = nil
                let task: URLSessionTask = handle.request.httpBodyStream == nil ? session.dataTask(with: handle.request) : session.uploadTask(withStreamedRequest: handle.request)
                task.resume()
                guard delegate.completed.wait(timeout: .now() + 25) == .success else { task.cancel(); fatalError("fixture timeout") }
                if let error = delegate.error { result = ["error": error] }
                else { result = ["status": delegate.status, "bytes": delegate.bytes] }
            } catch MinoNetworkError.offline { result = ["error": "MINO_OFFLINE"] }
            catch { result = ["error": String(describing: error)] }
            let data = try JSONSerialization.data(withJSONObject: result, options: [.sortedKeys])
            print(String(decoding: data, as: UTF8.self)); fflush(stdout)
        }
        sdk.close(); session.invalidateAndCancel()
    }
}
'''

def run(jdk=None, jars=None, swift=False):
    from mino_scout.runtime.records import RecordStore, Recorder
    from mino_scout.runtime.script_exec import Case, ScriptAbort
    from mino_scout.platform.network.contract import decode
    from mino_scout.executors.base import make_event_result, now_iso
    from mino_scout.schemas import EventStatus
    from mino_scout.server_comm.protocol import ScriptRun
    with tempfile.TemporaryDirectory(prefix='mino-mobile-network-') as temp:
        root = Path(temp); os.environ['MINO_SCOUT_DEV_HOME'] = str(root / 'config')
        from environment_fixture import authenticate
        authenticate('owner')
        sdk = root / 'sandbox'; sdk.mkdir()
        # A restarted app must not resurrect the previous worker's unrenewed fault file.
        stale = {'contract':'mobile_network_control.v1', 'application_id':'com.fixture', 'control_id':'abandoned',
            'session_id':'abandoned', 'challenge':'a'*64, 'lease_seq':0, 'lease_ms':10000,
            'conditions':{'offline':True,'latency_ms':0,'download_bps':0,'upload_bps':0}, 'capture_fields':[], 'disabled':False}
        (sdk / 'control.json').write_text(json.dumps(stale))
        if swift:
            (root / 'Harness.swift').write_text(_SWIFT_HARNESS)
            source = Path(__file__).resolve().parents[1] / 'mino_scout/templates/mobile_network/ios/MinoNetwork.swift'
            executable = root / 'Harness'
            subprocess.run(['swiftc', '-swift-version', '6', str(source), str(root / 'Harness.swift'), '-o', str(executable)], check=True)
            command = [str(executable), str(sdk)]
        else:
            if not jdk or not jars:
                raise ValueError('--jdk and --jars are required for the OkHttp backend')
            (root / 'Harness.java').write_text(_HARNESS)
            sdk_source = Path(__file__).resolve().parents[1] / 'mino_scout/templates/mobile_network/android/MinoNetwork.java'
            classes = root / 'classes'; classes.mkdir()
            classpath = str(Path(jars) / '*')
            subprocess.run([str(Path(jdk) / 'bin/javac'), '-cp', classpath, '-d', str(classes), str(sdk_source), str(root / 'Harness.java')], check=True)
            command = [str(Path(jdk) / 'bin/java'), '-cp', str(classes) + os.pathsep + classpath, 'Harness', str(sdk)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert process.stdout.readline().strip() == 'READY'
        calls = []
        slow_next = threading.Event()
        body = json.dumps({'data': {'id': 42}, 'padding': 'x'*60000, 'token': 'sdk-response-secret'}).encode()
        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            def log_message(self, *_): pass
            def do_GET(self):
                assert not swift or self.headers.get('X-Original-App-Session') == 'retained'
                calls.append('GET')
                if slow_next.is_set():
                    slow_next.clear(); time.sleep(.5)
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
            def do_POST(self):
                assert not swift or self.headers.get('X-Original-App-Session') == 'retained'
                data = self.rfile.read(int(self.headers.get('Content-Length', 0))); calls.append('POST')
                assert len(data) == 32768
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        url = f'http://127.0.0.1:{server.server_port}/api'
        def request(method='get'):
            process.stdin.write(method + ' ' + url + '\n'); process.stdin.flush()
            result = json.loads(process.stdout.readline())
            if result.get('error') and result.get('error') != 'MINO_OFFLINE':
                raise AssertionError('HTTP fixture failed: ' + str(result))
            return result
        platform = 'ios' if swift else 'android'
        executor_id = 'ios_wda' if swift else 'adb'
        lose_control_ack = threading.Event()
        class FilesExecutor:
            id = executor_id
            def supports(self, capability): return capability in {'mobile_network_read', 'mobile_network_control'}
            def execute(self, event, ctx):
                if event.capability_id == 'mobile_network_control':
                    from mino_scout.platform.network.contract import control
                    raw = control(event.params['control'], 'com.fixture')
                    temporary = sdk / 'control.tmp'; temporary.write_bytes(raw); temporary.replace(sdk / 'control.json')
                    data = {'control_written': True}
                    if lose_control_ack.is_set():
                        lose_control_ack.clear()
                        return make_event_result(event, status=EventStatus.BLOCKED, executor_used=executor_id, started_at=now_iso(), elapsed_ms=0,
                            summary='Synthetic lost native-file write acknowledgement', raw_response={'reason_code':'fixture_control_write_unknown', 'execution':{'execution_started':'no'}})
                else:
                    events = (sdk / 'events.jsonl').read_bytes() if (sdk / 'events.jsonl').exists() else b''
                    data = decode((sdk / 'status.json').read_bytes(), events)
                return make_event_result(event, status=EventStatus.PASS, executor_used=executor_id, started_at=now_iso(), elapsed_ms=0,
                    summary='Host SDK native-file fixture', raw_response={**data, 'execution': {'execution_started': 'no'}})
        repo = root / 'repo'; repo.mkdir(); (repo / 'config.yaml').write_text(f'apps:\n  APP:\n    platform: {platform}\n    package: com.fixture\n')
        (repo / 'C1.py').write_text('def run(case): pass\n')
        store = RecordStore(root / 'records')
        def new_case(attempt):
            payload = ScriptRun(run_id='run1', task_id='run1', attempt_id=attempt, session_id=attempt, case_id='C1', platform=platform, sn='host-sdk-fixture', repo_url='', script_path='C1.py', owner_user_id='owner')
            payload.device_hint = {'app_key': 'APP', 'app_id': 'app1', 'env': 'test'}
            store.create('run1', attempt, {**vars(payload), 'node_id': 'fixture', 'execution_unit_id': 'unit_' + attempt}, attempt); store.start('run1', attempt)
            core = SimpleNamespace(executors={executor_id: FilesExecutor()}, _recording=Recorder(store, 'run1', attempt))
            case = Case(core, payload, repo, deadline=time.monotonic()+60, stop=None, debug_source='def run(case): pass')
            case._tested_build = 'build1'
            return case, case.init(case.config.APP)
        try:
            assert json.loads((sdk / 'status.json').read_bytes())['active'] is False
            case, app = new_case('attempt1')
            assert app.network is app.network
            with app.network.expect_response(method='GET', path='/api', capture_fields=['data.id']) as response:
                assert request()['status'] == 200
            response.expect.status(200); response.expect.json_field('data.id', 42)
            # Changing public response attributes cannot forge the frozen observation.
            response.status = 500; response.expect.status(200)
            with app.network.conditions(latency_ms=300, download_bps=65536):
                started = time.monotonic()
                with app.network.expect_response(method='GET', path='/api', capture_fields=['data.id']) as response:
                    request()
                elapsed = time.monotonic() - started
                response.expect.conditions(latency_ms=300, download_bps=65536)
                response.expect.latency(5000, min_ms=1000)
                assert elapsed > 1
            with app.network.conditions(upload_bps=32768):
                with app.network.expect_response(method='POST', path='/api', capture_fields=['data.id']) as response:
                    request('post')
                response.expect.conditions(upload_bps=32768)
            before = len(calls)
            with app.network.conditions(offline=True):
                with app.network.expect_failure(method='GET', path='/api') as response:
                    assert request().get('error') == 'MINO_OFFLINE'
                response.expect.failure('offline'); response.expect.conditions(offline=True)
                assert len(calls) == before
            assert request()['status'] == 200
            # Failure evidence is preserved with the same record store used by Allure/defects.
            try: response.expect.failure('io_error')
            except ScriptAbort: pass
            else: raise AssertionError('wrong network failure did not fail')
            app.network.close(failed=True)
            with store._db('run1') as db:
                evidence = [json.loads(row[0]) for row in db.execute("SELECT data FROM events WHERE type='network/failure_evidence'")]
            assert len(evidence) == 1 and evidence[0]['artifact_id']
            assert 'sdk-response-secret' not in (sdk / 'events.jsonl').read_text()
            status = json.loads((sdk / 'status.json').read_bytes()); assert status['active'] is False and status['conditions']['offline'] is False
            assert request()['status'] == 200
            store.finish('run1', 'attempt1', {'status': 'fail', 'reason_code': 'assertion_failed', 'summary': 'expected network mismatch'})
            from mino_scout.runtime.allure_reports import AllureReports
            reports = AllureReports('owner', root=root / 'assets/reports')
            source = reports.source(store, 'run1', 'attempt1')
            with zipfile.ZipFile(reports._path(source['report_id']) / 'source.zip') as archive:
                result = json.loads(archive.read(next(name for name in archive.namelist() if name.endswith('-result.json'))))
                attachment = next(item for item in result['attachments'] if item['name'] == evidence[0]['artifact_id'])
                failure = json.loads(archive.read(attachment['source']))
                assert failure['contract'] == 'mobile_network_failure_evidence.v1' and failure['events']
                assert 'sdk-response-secret' not in json.dumps(failure)
            # Completed old requests and late responses to requests started before registration are not accepted.
            _, old_app = new_case('old-window')
            old_app.network.start(['data.id'])
            slow_next.set()
            delayed_result = []
            delayed = threading.Thread(target=lambda: delayed_result.append(request()), daemon=True); delayed.start()
            deadline = time.monotonic()+3
            while True:
                snapshot = old_app.network.read()
                if any(row['kind'] == 'request_started' for row in snapshot['events']): break
                assert time.monotonic() < deadline; time.sleep(.01)
            try:
                with old_app.network.expect_response(method='GET', path='/api', capture_fields=['data.id'], timeout_ms=800): pass
            except ScriptAbort as exc:
                assert exc.reason_code == 'network_expectation_timeout'
            else: raise AssertionError('late old request was accepted in new window')
            delayed.join(timeout=3); assert not delayed.is_alive() and delayed_result[0]['status'] == 200
            old_app.network.close()
            _, ambiguous_app = new_case('ambiguous-window')
            try:
                with ambiguous_app.network.expect_response(method='GET', path='/api', capture_fields=['data.id']):
                    request(); request()
            except ScriptAbort as exc:
                assert exc.reason_code == 'network_expectation_ambiguous'
            else: raise AssertionError('ambiguous responses accepted without occurrence')
            ambiguous_app.network.close()
            # The decoder fails closed on missing logs, arbitrary fields, secret fields and wrong identity types.
            valid_status = (sdk / 'status.json').read_bytes()
            valid_events = (sdk / 'events.jsonl').read_bytes()
            for mutation in ('gap', 'extra', 'secret', 'identity'):
                status_data = json.loads(valid_status)
                rows = [json.loads(line) for line in valid_events.splitlines()]
                if mutation == 'extra': rows[-1]['request_headers'] = {'Authorization': 'must-not-enter-records'}
                if mutation == 'secret':
                    captured_body = next(row['body'] for row in reversed(rows) if row.get('body'))
                    captured_body['fields']['data'] = {'found': True, 'available': True, 'value': {'password': 'must-not-enter-records'}}
                if mutation == 'identity': status_data['challenge'] = 123
                try: decode(json.dumps(status_data).encode(), b'' if mutation == 'gap' else b'\n'.join(json.dumps(row).encode() for row in rows))
                except ValueError: pass
                else: raise AssertionError('invalid evidence accepted: ' + mutation)
            from mino_scout.runtime.mobile_network_sdk import export
            sdk_export = export(platform, str(root / 'app-test-source'))
            assert export(platform, str(root / 'app-test-source')) == sdk_export
            edited = Path(sdk_export['files'][0]['path']); edited.write_text('app-owned change')
            try: export(platform, str(root / 'app-test-source'))
            except ValueError as exc: assert str(exc) == 'mobile_network_export_would_overwrite_changes'
            else: raise AssertionError('SDK export overwrote app source')
            assert edited.read_text() == 'app-owned change'
            _, ack_app = new_case('lost-control-ack')
            lose_control_ack.set()
            try: ack_app.network.start([])
            except ScriptAbort: pass
            else: raise AssertionError('lost control ACK was reported as success')
            assert ack_app.network._payload is not None
            ack_app.network.close(failed=True)
            assert json.loads((sdk / 'status.json').read_bytes())['active'] is False
            assert request()['status'] == 200
            # Lost worker/renewal automatically releases the application transport after its lease.
            case2, app2 = new_case('attempt2')
            app2.network.start([]); app2.network.apply({'offline': True, 'latency_ms': 0, 'download_bps': 0, 'upload_bps': 0})
            app2.network._stop.set()
            deadline = time.monotonic()+12
            while json.loads((sdk / 'status.json').read_bytes())['active']:
                assert time.monotonic() < deadline; time.sleep(.2)
            assert request()['status'] == 200
            app2.network.close()
            print(json.dumps({'ok': True, 'backend': 'real_urlsession_host_swift' if swift else 'real_okhttp_host_jvm', 'device_acceptance': False, 'http_requests': len(calls),
                'checks': ['real_sdk_compile', 'real_http', 'registered_window', 'read_only_status_json_assertions', 'frozen_response',
                           'measured_latency_download', 'measured_upload', 'offline_no_http_sent', 'finally_restore',
                           'failure_record_artifact', 'allure_network_attachment', 'late_old_request_rejection', 'ambiguity_rejection', 'invalid_evidence_rejection', 'sdk_export_idempotency_no_overwrite', 'body_secret_exclusion', 'worker_loss_lease_expiry', 'stale_startup_lease_not_replayed', 'lost_control_ack_cleanup_identity']}))
        except Exception:
            print((sdk / 'events.jsonl').read_text() if (sdk / 'events.jsonl').exists() else 'no SDK events', file=sys.stderr)
            print(json.dumps(getattr(locals().get('app'), '_native_network', SimpleNamespace(_ring=[]))._ring), file=sys.stderr)
            raise
        finally:
            if process.poll() is None:
                process.stdin.write('quit\n'); process.stdin.flush()
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired: process.kill(); process.wait()
            if process.returncode:
                print(process.stderr.read(), file=sys.stderr)
            server.shutdown(); server.server_close(); thread.join()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(); parser.add_argument('--jdk'); parser.add_argument('--jars'); parser.add_argument('--swift', action='store_true')
    args = parser.parse_args(); run(args.jdk, args.jars, args.swift)
