//! WAHA, the self-hosted WhatsApp HTTP API (<https://waha.devlike.pro>), for
//! Laravel Rust.
//!
//! This crate gives your application a typed client with every endpoint from
//! WAHA's OpenAPI spec, named connections for several WAHA hosts, and a `waha`
//! notification channel that sends notifications as WhatsApp messages.
//!
//! Register the provider in `src/app.rs`:
//!
//! ```rust,ignore
//! Application::configure()
//!     .with_providers(|providers| {
//!         providers.add(laravel_waha::WahaServiceProvider);
//!     })
//! ```
//!
//! Then inject the client into a handler, or resolve it anywhere else:
//!
//! ```rust,ignore
//! use laravel::container::Inject;
//! use laravel_waha::{MessageTextRequest, Waha};
//!
//! pub async fn ping(waha: Inject<Waha>) -> laravel::Result<&'static str> {
//!     waha.chatting()
//!         .send_text(MessageTextRequest {
//!             chat_id: "60123456789@c.us".into(),
//!             text: "Hello from Laravel Rust".into(),
//!             ..Default::default()
//!         })
//!         .await?;
//!
//!     Ok("sent")
//! }
//! ```

mod channel;
mod de;
pub mod models;
mod operations;

use std::collections::HashMap;
use std::sync::Arc;

use laravel::config::{Config, Env, Section};
use laravel::container::{Container, Registrar};
use laravel::foundation::ServiceProvider;
use laravel::http::Method;
use laravel::http::client::{self, PendingRequest};
use laravel::time::ExactDuration;
use serde::de::DeserializeOwned;

pub use channel::{WahaChannel, WahaMessage, chat_id};
pub use models::*;
pub use operations::*;

/// The package's settings, read from the environment.
///
/// An application may change them in `src/app.rs` with
/// `config.section_mut::<WahaConfig>()`.
#[derive(Debug, Clone, Section)]
pub struct WahaConfig {
    /// The WAHA server's URL, like `https://waha.example.com`.
    #[env("WAHA_BASE_URL")]
    pub base_url: Option<String>,

    /// Sent as the `X-Api-Key` header.
    #[env("WAHA_API_KEY")]
    pub api_key: Option<String>,

    /// The WAHA session that requests use unless a call names another one.
    #[env("WAHA_SESSION", default = "default")]
    pub session: String,

    /// How long each request may take, including WAHA downloading media
    /// for `send_image` and friends.
    #[env("WAHA_REQUEST_TIMEOUT", seconds, default = 60)]
    pub timeout: ExactDuration,
}

/// One extra WAHA host. Empty `api_key` and `session` fall back to the
/// default connection's values.
#[derive(Debug, Clone, Default)]
pub struct Connection {
    pub base_url: String,
    pub api_key: Option<String>,
    pub session: Option<String>,
}

/// Extra WAHA hosts, by name. Add them in `src/app.rs`:
///
/// ```rust,ignore
/// .with_config(|config, _| {
///     config.section_mut::<WahaConnections>().0.insert(
///         "marketing".into(),
///         Connection { base_url: "https://waha-2.example.com".into(), ..Default::default() },
///     );
/// })
/// ```
#[derive(Debug, Clone, Default)]
pub struct WahaConnections(pub HashMap<String, Connection>);

/// Errors from the WAHA client.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// The request failed, or WAHA answered with a status outside 2xx.
    /// Match [`client::Error::Status`] to read WAHA's response.
    #[error(transparent)]
    Http(#[from] client::Error),
    /// WAHA's response wasn't the JSON this client expected.
    #[error("WAHA's response isn't the expected JSON: {0}")]
    Decode(#[from] serde_json::Error),
    /// `WAHA_BASE_URL` isn't set.
    #[error("WAHA_BASE_URL isn't set")]
    NotConfigured,
    /// No connection has this name.
    #[error("the WAHA connection `{0}` isn't configured")]
    UnknownConnection(String),
}

/// The result of a WAHA call.
pub type Result<T> = std::result::Result<T, Error>;

/// The WAHA client: one WAHA host and session.
///
/// Its methods group WAHA's endpoints the way WAHA's own docs do, so
/// `waha.sessions().list(Default::default())` lists the host's sessions.
/// Requests go through Laravel's HTTP client, so `client::fake()` fakes them
/// in your tests.
#[derive(Debug, Clone)]
pub struct Waha {
    base_url: Option<Arc<str>>,
    api_key: Option<Arc<str>>,
    session: Arc<str>,
    timeout: ExactDuration,
    connections: Arc<HashMap<String, Waha>>,
}

impl Waha {
    /// Builds the client from the package's settings.
    pub fn from_config(config: &WahaConfig, connections: &WahaConnections) -> Self {
        let base = Self {
            base_url: config.base_url.as_deref().filter(|url| !url.is_empty()).map(trim_url),
            api_key: config.api_key.as_deref().filter(|key| !key.is_empty()).map(Arc::from),
            session: Arc::from(config.session.as_str()),
            timeout: config.timeout,
            connections: Arc::default(),
        };

        let named = connections
            .0
            .iter()
            .map(|(name, connection)| {
                let client = Self {
                    base_url: Some(trim_url(&connection.base_url)),
                    api_key: connection
                        .api_key
                        .as_deref()
                        .map(Arc::from)
                        .or_else(|| base.api_key.clone()),
                    session: connection
                        .session
                        .as_deref()
                        .map(Arc::from)
                        .unwrap_or_else(|| base.session.clone()),
                    ..base.clone()
                };
                (name.clone(), client)
            })
            .collect();

        Self {
            connections: Arc::new(named),
            ..base
        }
    }

    /// A copy of the client that uses another WAHA session for every call
    /// that takes one.
    pub fn with_session(&self, session: impl AsRef<str>) -> Self {
        Self {
            session: Arc::from(session.as_ref()),
            ..self.clone()
        }
    }

    /// The client for a named connection. `"default"` returns this client.
    pub fn connection(&self, name: &str) -> Result<Self> {
        if name.is_empty() || name == "default" {
            return Ok(self.clone());
        }
        self.connections
            .get(name)
            .cloned()
            .ok_or_else(|| Error::UnknownConnection(name.to_owned()))
    }

    /// The WAHA session this client uses.
    pub fn session(&self) -> &str {
        &self.session
    }

    /// A request to a WAHA endpoint this crate doesn't cover yet. It carries
    /// the base URL, API key, timeouts, and `ensure_successful`:
    ///
    /// ```rust,ignore
    /// let version = waha.request(Method::GET, "/api/server/version")?.await?;
    /// ```
    pub fn request(&self, method: Method, path: &str) -> Result<PendingRequest> {
        let base_url = self.base_url.as_deref().ok_or(Error::NotConfigured)?;
        let mut request = client::base_url(base_url)
            .accept_json()
            .timeout(self.timeout)
            .ensure_successful();
        if let Some(key) = &self.api_key {
            request = request.header("X-Api-Key", key.as_ref());
        }
        Ok(request.request(method, path))
    }
}

fn trim_url(url: &str) -> Arc<str> {
    Arc::from(url.trim_end_matches('/'))
}

/// Decodes a JSON response. An empty body decodes as JSON `null`, so
/// endpoints that answer with nothing return `Value::Null`.
pub(crate) fn decode<T: DeserializeOwned>(response: client::Response) -> Result<T> {
    let body = response.bytes();
    if body.iter().all(u8::is_ascii_whitespace) {
        return Ok(serde_json::from_slice(b"null")?);
    }
    Ok(serde_json::from_slice(body)?)
}

/// Registers the WAHA settings, the [`Waha`] client, and the `waha`
/// notification channel.
pub struct WahaServiceProvider;

impl ServiceProvider for WahaServiceProvider {
    fn config(&self, config: &mut Config, env: &Env) {
        config.discover(env!("CARGO_CRATE_NAME"), env);
        config.set(WahaConnections::default());
    }

    fn register(&self, app: &mut Registrar) {
        app.singleton(async |app| {
            let config = app.config();
            Ok(Waha::from_config(
                config.section::<WahaConfig>(),
                config.section::<WahaConnections>(),
            ))
        });
    }

    async fn boot(&self, app: &Container) -> laravel::Result<()> {
        let config = app.config();
        let settings = config.section::<WahaConfig>();
        if let Some(url) = settings.base_url.as_deref().filter(|url| !url.is_empty()) {
            check_url("WAHA_BASE_URL", url)?;
        }
        for (name, connection) in &config.section::<WahaConnections>().0 {
            check_url(
                &format!("the WAHA connection `{name}`'s base_url"),
                &connection.base_url,
            )?;
        }
        Ok(())
    }
}

fn check_url(label: &str, url: &str) -> laravel::Result<()> {
    let valid = (url.starts_with("http://") || url.starts_with("https://"))
        && url.split("://").nth(1).is_some_and(|rest| !rest.is_empty());
    if valid {
        Ok(())
    } else {
        Err(laravel::abort_with(
            500,
            format!("{label} `{url}` isn't an http(s) URL"),
        ))
    }
}
