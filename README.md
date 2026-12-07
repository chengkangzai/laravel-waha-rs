# WAHA for Laravel Rust

[![Tests](https://github.com/chengkangzai/laravel-waha-rs/actions/workflows/tests.yml/badge.svg)](https://github.com/chengkangzai/laravel-waha-rs/actions/workflows/tests.yml)
[![Crates.io](https://img.shields.io/crates/v/laravel-waha.svg)](https://crates.io/crates/laravel-waha)

A [Laravel Rust](https://laravel.com/rust) package for [WAHA](https://waha.devlike.pro), the self-hosted WhatsApp HTTP API.

- A typed async client for every WAHA endpoint (184 operations, generated from WAHA's OpenAPI spec)
- A `waha` notification channel, so notifications can go out as WhatsApp messages
- Named connections for several WAHA hosts
- Requests go through Laravel's HTTP client, so `client::fake()` fakes them in your tests

Also available for [Laravel PHP](https://github.com/chengkangzai/laravel-waha-saloon-sdk) and [Laravel Go](https://github.com/chengkangzai/laravel-waha-go).

> [!WARNING]
> Laravel Rust is in beta (0.x), and so is this crate. Expect breaking changes before 1.0.

## Installation

```shell
cargo add laravel-waha
```

Register the provider in `src/app.rs`:

```rust
Application::configure()
    .with_providers(|providers| {
        providers.add(laravel_waha::WahaServiceProvider);
    })
```

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `WAHA_BASE_URL` | | Your WAHA server, like `https://waha.example.com` |
| `WAHA_API_KEY` | | Sent as the `x-api-key` header |
| `WAHA_SESSION` | `default` | The session used when a call doesn't name one |
| `WAHA_REQUEST_TIMEOUT` | `60` | Seconds per request. Keep it generous for media sends |

If `WAHA_BASE_URL` isn't an http(s) URL, the application won't boot.

### Several WAHA hosts

Add named connections in `src/app.rs`. Empty `api_key` and `session` fields fall back to the default connection's values:

```rust
use laravel_waha::{Connection, WahaConnections};

Application::configure()
    .with_config(|config, _| {
        config.section_mut::<WahaConnections>().0.insert(
            "marketing".into(),
            Connection { base_url: "https://waha-2.example.com".into(), ..Default::default() },
        );
    })
```

## Usage

Inject `Waha` into a handler, or call `laravel::resolve::<Waha>()` from a job or command. Its methods follow the groups in WAHA's docs: `sessions()`, `chatting()`, `chats()`, `contacts()`, `groups()`, `channels()`, `labels()`, `status()`, `presence()` and so on.

```rust
use laravel::container::Inject;
use laravel_waha::{MessageTextRequest, Waha, chat_id};

pub async fn notify(waha: Inject<Waha>) -> laravel::Result<String> {
    let message = waha
        .chatting()
        .send_text(MessageTextRequest {
            chat_id: chat_id("+60 12-345 6789"), // "60123456789@c.us"
            text: "Your table is ready!".into(),
            ..Default::default()
        })
        .await?;

    Ok(message.id)
}
```

The client fills in the `session` path parameter, query parameter or body field for you. To use another session or host:

```rust
let sales = waha.with_session("sales");
let marketing = waha.connection("marketing")?;
```

Errors are `laravel_waha::Error`. A non-2xx response is `Error::Http(client::Error::Status(response))`:

```rust
use laravel::http::client;
use laravel_waha::Error;

match waha.sessions().start().await {
    Err(Error::Http(client::Error::Status(response))) if response.status() == 404 => {
        // The session doesn't exist...
    }
    result => { result?; }
}
```

To call an endpoint the generated client doesn't cover yet, `request` gives you a request that already has the base URL, API key and timeout:

```rust
let version = waha.request(Method::GET, "/api/server/version")?.await?;
```

## Notifications

Have your notifiable implement `Receives<WahaChannel>`. Returning `None` skips WhatsApp for that user:

```rust
use laravel::notification::Receives;
use laravel_waha::{WahaChannel, chat_id};

impl Receives<WahaChannel> for User {
    fn route(&self) -> Option<String> {
        self.phone.as_deref().map(chat_id)
    }
}
```

Then add a `#[via(WahaChannel)]` method to the notification:

```rust
use laravel::notification;
use laravel_waha::{WahaChannel, WahaMessage};

#[notification]
impl OrderShipped {
    #[via(WahaChannel)]
    fn whatsapp(&self, _user: &User) -> WahaMessage {
        WahaMessage::new(format!("Order #{} has shipped.", self.order.id))
    }
}
```

A `WahaMessage` can also attach a file by URL (images go as photos, anything else as a document), or send through another connection or session:

```rust
WahaMessage::new("Here's your invoice.")
    .file(invoice_url, "application/pdf")
    .connection("marketing")
```

Queued notifications retry on connection errors, 5xx responses, and 408, 409 and 429. Any other 4xx (a bad chat ID or a missing session, say) won't be retried.

The channel ignores the body of WAHA's reply. Its shape depends on the WAHA engine, and a reply that didn't decode would otherwise fail a message WhatsApp already accepted and trigger a duplicate send.

## Testing

Fake WAHA with Laravel's HTTP fake:

```rust
use laravel::http::client;
use serde_json::json;

#[laravel::test]
async fn notifies_the_customer(app: Application) {
    let http = client::fake().with("waha.example.com/*", json!({ "id": "true_1@c.us_ABC" }));

    app.post("/orders/1/ship").await.assert_ok();

    http.assert_sent(|request| {
        request.url().ends_with("/api/sendText") && request.data()["chatId"] == "60123456789@c.us"
    });
}
```

To check that a notification was sent without looking at the HTTP request, use `notification::fake()`.

## Webhooks

WAHA's webhook payloads are generated too (`WahaWebhookMessage`, `WahaWebhookSessionStatus` and so on). They implement `Deserialize`, so you can accept them as `Json<WahaWebhookMessage>` in your own route.

## Regenerating the client

The client comes from `openapi/waha.openapi.json` (WAHA 2026.9.2). To update it, replace that file and run:

```shell
python3 scripts/generate.py rust openapi/waha.openapi.json src
```

`laravel-waha-go` uses the same generator script, so the two SDKs name things the same way.

## Testing this crate

```shell
cargo test
```

To check that the generated types decode a real server's payloads (read-only, sends nothing):

```shell
WAHA_LIVE_URL=https://waha.example.com WAHA_LIVE_KEY=... WAHA_LIVE_SESSION=default \
    cargo test --test live -- --ignored --nocapture
```

## License

MIT. See [LICENSE.md](LICENSE.md).
