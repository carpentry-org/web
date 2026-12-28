#!/usr/bin/env bash
# end-to-end smoke test: runs test/smoke-server.carp, drives it with curl, builds examples/todo
set -euo pipefail
cd "$(dirname "$0")/.."

PORT=8437
BASE="http://127.0.0.1:$PORT"
WORK=$(mktemp -d)
LOG=smoke-server.log

echo "smoke: compiling server"
carp -b test/smoke-server.carp

echo "smoke: compiling examples/todo/server.carp"
carp -b examples/todo/server.carp

./out/smoke-server > "$LOG" 2>&1 < /dev/null &
SERVER_PID=$!
cleanup() {
  kill "$SERVER_PID" 2>/dev/null || true
  pkill -f 'out/smoke-server' 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT INT TERM

echo "smoke: waiting for server"
up=0
for _ in $(seq 1 90); do
  if curl -sf --max-time 2 "$BASE/ok" >/dev/null 2>&1; then up=1; break; fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
  sleep 1
done
if [ "$up" != 1 ]; then
  echo "FAIL: server did not answer; diagnostics follow"
  curl -v --max-time 5 "$BASE/ok" 2>&1 || true
  lsof -nP -i :$PORT 2>&1 || true
  ps aux | grep -E 'smoke-server' | grep -v grep || true
  exit 1
fi

fail() { echo "FAIL: $1"; exit 1; }
check() { echo "smoke: $1"; }

# NUL-free payload (bodies pass through String). No pipe here may have an
# early-closing reader: CI runners ignore SIGPIPE, and macOS tr/base64 spin
# forever on EPIPE, which hung this step at the job timeout three times.
head -c 75000 /dev/urandom | base64 > "$WORK/b64"
head -c 100000 "$WORK/b64" > "$WORK/body"
check "payload ready ($(wc -c < "$WORK/body") bytes)"

# 1. basic GET
check "GET /ok"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "GET /ok"

# 2. a 100KB body arrives whole (the original >4KB truncation bug)
check "100KB upload"
curl -sf --max-time 30 --data-binary @"$WORK/body" \
  -H 'Content-Type: application/octet-stream' \
  -o "$WORK/echo" "$BASE/echo" || fail "100KB POST errored"
cmp -s "$WORK/body" "$WORK/echo" || fail "100KB body was not echoed intact"

# 3. a chunked body is reassembled and decoded before dispatch
check "chunked upload"
curl -sf --max-time 30 -H 'Transfer-Encoding: chunked' \
  --data-binary @"$WORK/body" -o "$WORK/chunked" "$BASE/echo" \
  || fail "chunked POST errored"
cmp -s "$WORK/body" "$WORK/chunked" || fail "chunked body was not decoded intact"

# 4. a binary multipart upload keeps every byte, NULs included. The body is
# A NUL B NUL C: 5 bytes summing to 198, which a String-based decode cuts to
# one byte and reports as zero parts.
check "binary multipart upload"
printf 'A\000B\000C' > "$WORK/bin"
UP=$(curl -sf --max-time 30 -F "f=@$WORK/bin" "$BASE/upload")
[ "$UP" = "parts=1 len=5 sum=198" ] || fail "binary multipart upload (got: $UP)"

# 5. the same upload, chunked, goes through the byte-level dechunker
check "chunked binary multipart upload"
UPC=$(curl -sf --max-time 30 -H 'Transfer-Encoding: chunked' \
  -F "f=@$WORK/bin" "$BASE/upload")
[ "$UPC" = "parts=1 len=5 sum=198" ] \
  || fail "chunked binary multipart upload (got: $UPC)"

# a body that is not text reaches the handler whole, on a reused connection
check "binary body"
head -c 300000 /dev/urandom > "$WORK/blob"
SHA=$(python3 -c 'import hashlib, sys
print(hashlib.sha1(open(sys.argv[1], "rb").read()).hexdigest())' "$WORK/blob")
GOT=$(curl -sf --max-time 30 -w ' %{num_connects} ' \
    -T "$WORK/blob" "$BASE/sha1" \
  --next -sf --max-time 30 -w ' %{num_connects} ' -H 'Transfer-Encoding: chunked' \
    -T "$WORK/blob" "$BASE/sha1" \
  --next -sf --max-time 10 -w ' %{num_connects}' "$BASE/ok") \
  || fail "binary PUT errored"
[ "$GOT" = "$SHA 1 $SHA 0 ok 0" ] || fail "binary body (got: $GOT, sent: $SHA)"

check "binary response"
curl -sf --max-time 30 --data-binary @"$WORK/blob" \
  -o "$WORK/blob-back" "$BASE/echo-bytes" || fail "binary response errored"
cmp -s "$WORK/blob" "$WORK/blob-back" || fail "binary response was cut"

# 6. normalization: the handler sees a plain body with a Content-Length
check "normalization"
META=$(curl -sf --max-time 10 -H 'Transfer-Encoding: chunked' \
  --data-binary 'hello world' "$BASE/meta")
[ "$META" = "plain 11" ] || fail "normalization (got: $META)"

# 7. the server answers Expect: 100-continue with an interim response
check "100-continue"
curl -sf --max-time 30 -H 'Expect: 100-continue' \
  --data-binary @"$WORK/body" -o /dev/null "$BASE/echo" -v 2> "$WORK/expect.log" \
  || fail "expect POST errored"
grep -q 'HTTP/1.1 100 Continue' "$WORK/expect.log" \
  || fail "no 100 Continue interim response"

# 8. keep-alive: two requests reuse one connection
check "keep-alive"
# curl prints one new-connection count per transfer; 0 on the second means
# it reused the first. curl's -v wording for this differs between versions.
CONNS=$(curl -sf --max-time 10 -o /dev/null -o /dev/null -w '%{num_connects} ' \
  "$BASE/ok" "$BASE/ok") || fail "keep-alive requests errored"
[ "$CONNS" = "1 0 " ] || fail "connection was not reused (new connections per request: $CONNS)"

# 9. malformed framing is rejected with a 400
check "malformed framing"
CODE=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' \
  -H 'Transfer-Encoding: gzip' --data-binary 'x' "$BASE/echo")
[ "$CODE" = "400" ] || fail "non-chunked Transfer-Encoding not rejected (got: $CODE)"

# 10. a byte range yields 206 Partial Content with the requested bytes
check "byte range"
RH=$(curl -s --max-time 10 -D - -o "$WORK/range" -r 0-4 "$BASE/static/index.html")
echo "$RH" | grep -qi '206 Partial Content' || fail "range request not 206"
echo "$RH" | grep -qi 'Content-Range: bytes 0-4/11' || fail "wrong Content-Range"
[ "$(cat "$WORK/range")" = "root " ] || fail "range body wrong (got: $(cat "$WORK/range"))"

# 11. an open-ended range reassembles to the whole file
check "open range"
[ "$(curl -s --max-time 10 -r 0- "$BASE/static/index.html")" \
  = "$(cat test/static-fixtures/index.html)" ] || fail "open range mismatch"

# 12. a range past the end is rejected with 416
check "unsatisfiable range"
CODE=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' \
  -r 100-200 "$BASE/static/index.html")
[ "$CODE" = "416" ] || fail "unsatisfiable range not 416 (got: $CODE)"

# 13. a range-set is answered with its first satisfiable range
check "multi-range"
RH=$(curl -s --max-time 10 -D - -o "$WORK/multi" \
  -H 'Range: bytes=0-3, -2' "$BASE/static/index.html")
echo "$RH" | grep -qi 'Content-Range: bytes 0-3/11' || fail "multi-range Content-Range"
[ "$(cat "$WORK/multi")" = "root" ] || fail "multi-range body (got: $(cat "$WORK/multi"))"

# a file with NUL bytes arrives whole, and a directory is a 404
check "binary file"
curl -sf --max-time 10 -o "$WORK/png" "$BASE/png" || fail "binary file errored"
cmp -s test/static-fixtures/img/red.png "$WORK/png" || fail "binary file was cut"

check "directory"
CODE=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' "$BASE/dir" || true)
[ "$CODE" = "404" ] || fail "sendfile of a directory not 404 (got: $CODE)"

# a HEAD for a missing file has no body, so the next status line starts a line
# (curl drops such a body silently)
check "HEAD of a missing file"
exec 3<> "/dev/tcp/127.0.0.1/$PORT"
printf '%s /missing HTTP/1.1\r\nHost: x\r\nConnection: %s\r\n\r\n' \
  HEAD keep-alive GET close >&3
cat <&3 > "$WORK/head"
exec 3>&-
[ "$(grep -c '^HTTP/1.1 404 ' "$WORK/head")" = 2 ] \
  || fail "HEAD of a missing file has a body"

# 14. headers whose byte length exceeds their character count are answered,
#     not aborted on
WIDE=$(printf '\303\244\303\244\303\244\303\244\303\244')
check "non-ASCII Range"
CODE=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' \
  -H "Range: $WIDE" "$BASE/static/index.html")
[ "$CODE" = "200" ] || fail "non-ASCII Range not served whole (got: $CODE)"

check "non-ASCII Content-Type"
BODY=$(curl -s --max-time 10 -H "Content-Type: $WIDE$WIDE$WIDE$WIDE" \
  --data-binary 'a=1' "$BASE/form")
[ "$BODY" = "none" ] || fail "non-ASCII Content-Type decoded a form (got: $BODY)"

check "server survived"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "server died on a non-ASCII header"

# 15. a Server-Sent Events stream opens, pushes on connect, and keeps ticking.
#     curl is cut off by --max-time because the stream never ends.
check "SSE stream"
curl -s --max-time 5 --no-buffer -H 'Last-Event-ID: 77' \
  -D "$WORK/sse.head" -o "$WORK/sse.body" "$BASE/events" || true
grep -qi '^HTTP/1.1 200' "$WORK/sse.head" || fail "SSE stream not 200"
grep -qi '^content-type: text/event-stream' "$WORK/sse.head" \
  || fail "SSE stream has the wrong Content-Type"
grep -qi '^cache-control: no-cache' "$WORK/sse.head" || fail "SSE stream is cached"
if grep -qi '^content-length:' "$WORK/sse.head"; then
  fail "SSE stream head carries a Content-Length"
fi
grep -q '^event: ready$' "$WORK/sse.body" || fail "no connect event on the stream"
grep -q '^data: 77$' "$WORK/sse.body" || fail "Last-Event-ID did not reach the handler"
TICKS=$(grep -c '^data: tick$' "$WORK/sse.body" || true)
[ "${TICKS:-0}" -ge 2 ] || fail "stream stopped ticking (got $TICKS ticks)"

# 16. a tick that queues nothing sends a keep-alive comment instead
check "SSE keep-alive comment"
curl -s --max-time 5 --no-buffer -o "$WORK/quiet.body" "$BASE/quiet" || true
grep -q '^data: hi$' "$WORK/quiet.body" || fail "no connect event on the quiet stream"
KEEPS=$(grep -c '^:$' "$WORK/quiet.body" || true)
[ "${KEEPS:-0}" -ge 2 ] || fail "quiet stream sent no keep-alives (got $KEEPS)"

check "server survived the stream"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "server died on an SSE stream"

# 17. the upgrade handshake and the frame loop, driven by a client that shares
#     no code with the server (python3 standard library only)
check "WebSocket end to end"
python3 test/ws-smoke.py "$PORT" "$SERVER_PID" || fail "WebSocket checks failed"

check "server survived the WebSocket checks"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "server died on a WebSocket connection"

# 18. requests pipelined in one write are each answered, in order (curl cannot
#     pipeline, so this client is python3 too)
check "pipelining"
python3 test/pipeline-smoke.py "$PORT" || fail "pipelining checks failed"

check "server survived pipelining"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "server died on pipelined requests"

# 19. a request over a size limit is answered, and a client that is still
#     sending can read the answer
check "size limits"
python3 test/limits-smoke.py "$PORT" || fail "size limit checks failed"

check "server survived the oversized requests"
[ "$(curl -sf --max-time 10 "$BASE/ok")" = "ok" ] || fail "server died on an oversized request"

# 20. a server with workers stops on a signal to its parent, and replaces a
#     worker that ends
check "workers"
python3 test/workers-smoke.py "$((PORT + 1))" || fail "worker checks failed"

# 21. a server that has to stop finishes what it has started
check "clean stop"
python3 test/stop-smoke.py "$((PORT + 20))" || fail "clean stop checks failed"

echo "smoke: all checks passed"
