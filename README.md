# web

A web framework for Carp with routing, middleware, WebSocket and Server-Sent
Events support, JSON integration, and concurrent connection handling via
kqueue/epoll.

## Installation

```clojure
(load "git@github.com:carpentry-org/web@0.15.0")
```

## Usage

Define handler functions and register them with `defserver`:

```clojure
(load "git@github.com:carpentry-org/web@0.15.0")

(defn hello [req params]
  (Response.text @"Hello, world!"))

(defn greet [req params]
  (let [name (Map.get params "name")]
    (Response.text (fmt "Hello, %s!" &name))))

(defserver "0.0.0.0" 8080
  (GET "/"             hello)
  (GET "/hello/:name"  greet))
```

### Handlers

A handler is `(Fn [&Request &(Map String String)] Response)`. It receives
the parsed HTTP request and a map of path parameters captured by `:name`
segments in the route pattern. Middleware before-hooks can add entries to
this map for downstream use.

### Routing

Routes are matched in registration order. Pattern segments starting with
`:` capture the corresponding path segment. A `*` as the last segment
captures the rest of the path:

```clojure
(GET "/users/:id"     get-user)
(GET "/api/*"         api-catch-all)  ; params has "*" = "the/rest"
(GET "/users/:id/*"   user-sub)       ; both :id and * captured
```

Unmatched requests go through the error handler.

### Middleware

Before-hooks run before route dispatch, after-hooks run after. Both
receive the params map, so hooks can annotate it for downstream use.
Before-hooks also run before a WebSocket or an event stream opens, and an
answer from one refuses it.

```clojure
(defn require-auth [req params]
  (if (has-token req)
    (Maybe.Nothing)                        ; continue
    (Maybe.Just (Response.text @"denied")))) ; short-circuit

(defn add-header [req params resp]
  (Response.with-header resp @"X-Server" @"carp"))

(defserver "0.0.0.0" 3000
  (before require-auth)
  (after add-header)
  (GET "/" hello))
```

### CORS

```clojure
(defserver "0.0.0.0" 3000
  (CORS.configure @"http://localhost:5173")
  (before CORS.before-hook)
  (after CORS.after-hook)
  (GET "/api/data" handler))
```

### Cookies

```clojure
(defn login [req params]
  (-> (Response.text @"logged in")
      (Response.set-simple-cookie @"session" @"abc123")))
```

`set-simple-cookie` uses `Path=/`, `HttpOnly`, `SameSite=Lax`. For full
control, use `Response.set-cookie` with a `Cookie` value from the `http`
library.

`Request.signed-cookie` returns only values that the app has signed with
`Cookie.sign`:

```clojure
(defn login [req params]
  (-> (Response.text @"logged in")
      (Response.set-simple-cookie @"user" (Cookie.sign "alice"))))

(defn whoami [req params]
  (Response.text (Maybe.from (Request.signed-cookie req "user") @"nobody")))

(defserver "0.0.0.0" 3000
  (cookie-secret (Maybe.unsafe-from (IO.getenv "COOKIE_SECRET")))
  (GET "/login" login)
  (GET "/whoami" whoami))
```

Without a secret, or with an empty one, every signed cookie counts as invalid.

### Request logging

```clojure
(load "git@github.com:carpentry-org/simplelog@<version>")

(defserver "0.0.0.0" 3000
  (SimpleLog.install Log.INFO)
  (before log-before)
  (after log-after)
  (GET "/" hello))
```

Prints `GET /path 200 3ms` for each request. Works with any `log` backend
(simplelog, filelog, or your own).

### Response helpers

```clojure
(Response.text @"plain text")
(Response.html @"<h1>hi</h1>")
(Response.json &json-value)
(Response.bytes @"image/png" png) ; an (Array Byte)
(Response.file "path/to/file.pdf")
(Response.not-found)
(Response.bad-request)
(Response.redirect @"/other")
(Response.with-header resp @"X-Custom" @"value")
(Response.with-status resp 201 @"Created")
```

### Static files

```clojure
(defserver "0.0.0.0" 3000
  (GET "/api/health" health-check)
  (static "public"))
```

Serves `public/index.html` at `/` and a subdirectory's `index.html` at its
path. Paths with `..` return 404. Content types are inferred from file
extensions.

### Custom error pages

```clojure
(defn my-errors [req code msg]
  (Response.html (fmt "<h1>%d %s</h1>" code &msg)))

(defserver "0.0.0.0" 3000
  (errors my-errors)
  (GET "/" hello))
```

The error handler receives the request, status code, and reason phrase.

### Form parsing

```clojure
(defn handle-login [req params]
  (let [form (Form.decode-request req)]
    (Response.text (fmt "hello %s" &(Map.get &form "username")))))
```

`Form.decode` decodes `application/x-www-form-urlencoded` bodies. Handles
`+` as space and percent-encoding.

### File uploads

```clojure
(defn handle-upload [req params]
  (match (Form.decode-multipart-request-bytes req)
    (Result.Success parts)
      (Response.text (fmt "got %d parts" (Array.length &parts)))
    (Result.Error e) (Response.bad-request)))
```

`Form.decode-multipart-request-bytes` decodes a `multipart/form-data` body into
`BinaryPart`s, whose bodies are `(Array Byte)`. Use it for anything that can
carry a file. `Form.decode-multipart-request` returns `FormPart`s instead,
whose bodies are `String`s and so end at their first NUL byte, which leaves a
binary upload truncated or with no parts at all.

### Binary bodies

`Request.body` is a `String` and ends at its first NUL byte. When the body itself
is a file, such as an image or a zip, `Request.body-bytes` returns all of it as
an `(Array Byte)`:

```clojure
(defn put-image [req params]
  (let [png (Request.body-bytes req)]
    (Response.text (fmt "got %d bytes" (Array.length &png)))))

(defserver "0.0.0.0" 3000
  (PUT "/image" put-image))
```

Call it while the request is being served, in a handler or in a before- or
after-hook.

The body of a `Response` is an `(Array Byte)`, and `Response.bytes` makes a
response from one. `Response.body-string` returns the body as text, up to its
first NUL byte.

### Chunked responses

```clojure
(defn stream [req params]
  (Response.chunked 200 @"text/plain"
    &[@"chunk one\n" @"chunk two\n"]))
```

The chunks are pre-encoded with `Transfer-Encoding: chunked` framing. The
client can start processing before the full response arrives.

### WebSocket

Register WebSocket routes with `(WS pattern handler)`. The handler
receives a `WSEvent` (Connect, Message, or Close), the path parameters,
and a `WebSocket` handle for sending messages:

```clojure
(defn echo [event params ws]
  (match-ref event
    (WSEvent.Connect) (WebSocket.send ws "connected")
    (WSEvent.Message msg) (WebSocket.send ws &(fmt "echo: %s" msg))
    (WSEvent.Binary data) (WebSocket.send-binary ws data)
    (WSEvent.Close) ()))

(defserver "0.0.0.0" 3000
  (GET  "/api/data" api-handler)
  (WS   "/ws/echo"  echo))
```

The upgrade handshake (RFC 6455) is handled automatically. Once upgraded,
the connection uses WebSocket framing over the same non-blocking event
loop. Text frames, binary frames, ping/pong, and close frames are
supported. Every connection gets one `Close` as its last event, also when it
drops.

The handler doesn't see the request, but before-hooks do, and what they add to
`params` reaches it with every event:

```clojure
(defn require-login [req params]
  (match (Request.signed-cookie req "user")
    (Maybe.Just user) (do (Map.put! params &@"user" &user) (Maybe.Nothing))
    (Maybe.Nothing)
      (Maybe.Just
        (Response.with-status (Response.text @"denied") 401 @"Unauthorized"))))

(defn chat [event params ws]
  (match-ref event
    (WSEvent.Message msg)
      (WebSocket.send ws &(fmt "%s: %s" &(Map.get params "user") msg))
    _ ()))

(defserver "0.0.0.0" 3000
  (cookie-secret (Maybe.unsafe-from (IO.getenv "COOKIE_SECRET")))
  (before require-login)
  (WS "/chat" chat))
```

The hooks run once, when the connection opens, so a login that ends later
doesn't close it. Any website can open a WebSocket to yours in the browser of a
visitor, so check the `Origin` header in a hook, too (RFC 6455 §10.2).

### Server-Sent Events

Register event-stream routes with `(SSE pattern handler)`. The handler
receives an `SSEEvent` (Connect, Tick, or Close), the path parameters, and
an `SSEStream` handle for queueing events:

```clojure
(defn clock [event params s]
  (match-ref event
    (SSEEvent.Connect) (SSEStream.send-event s "ready" "")
    (SSEEvent.Tick) (SSEStream.send s &(Int.str (System.time)))
    (SSEEvent.Close) ()))

(defserver "0.0.0.0" 3000
  (GET "/api/data" api-handler)
  (SSE "/events"   clock))
```

A GET on the pattern is answered with an open `text/event-stream` response.
`Tick` fires every `App.sse-tick-interval` seconds; if the handler queues
nothing, a comment line goes out to keep the stream alive through proxies.
Streams are exempt from the HTTP idle timeouts and are never closed for
being quiet. A reconnecting client's `Last-Event-ID` header is available as
`(SSEStream.last-event-id s)`.

The `SSE` module encodes the wire format on its own, so a handler can build
events with an id and a reconnection time and queue them with
`SSEStream.send-raw`:

```clojure
(SSEStream.send-raw s
  (SSE.encode (Maybe.Just @"progress") "42%" (Maybe.Just @"7") (Maybe.Nothing)))
```

### Concurrent connections

The server uses kqueue (macOS) or epoll (Linux) in a single-threaded,
non-blocking event loop. HTTP keep-alive is supported. WebSocket, event
stream, and HTTP connections share the same event loop. Large responses
drain across multiple writable events without stalling other connections.

### Workers

```clojure
(defserver "0.0.0.0" 3000
  (workers 4)
  (GET "/" hello))
```

`(workers 4)` serves with four processes, each with its own memory. SIGTERM or
SIGINT to their parent stops them all, and a worker that ends is replaced.
Any other signal that ends the parent, such as SIGHUP, SIGQUIT or SIGKILL,
leaves the workers running, and they share the port with the next server.

### Stopping

On SIGTERM or SIGINT, or once the app sets `App.running` to `false`, the server
accepts no more connections and finishes what it has started:

- A request that has begun to arrive is answered, and answers on their way are
  sent to the end. New answers say `Connection: close`, and a connection without
  a request is closed after a second of silence.
- The handler of an event stream gets `SSEEvent.Close`, and the stream ends.
- The handler of a WebSocket gets `WSEvent.Close`, and the client a Close frame
  with code 1001. What a handler queues on `Close` is sent before the end.

This takes at most `App.stop-timeout` seconds. Connections that are still open
then are cut, and a line on stderr says how many. The time counts from the
signal, also while a handler runs, so requests that wait behind a handler that
takes longer are cut. If the app sets `App.running`, the time counts from the
return of the running handler. The default of 8 fits `docker stop`, which kills
after 10, and 0 stops at once:

```clojure
(defserver "0.0.0.0" 3000
  (set! App.stop-timeout 25)
  (GET "/" hello))
```

A second signal of the same kind ends the server without waiting. It is the only
way to end one with a handler that never returns, because the limit is checked
between handlers. As the first process of a container, a server without workers
needs `docker run --init` for that.

A container can still lose the end of an answer that said `Connection: close`
before the signal, because the server no longer waits until it has arrived.

## Testing

```
carp -x test/web.carp
carp -x test/websocket.carp
```

<hr/>

Have fun!
