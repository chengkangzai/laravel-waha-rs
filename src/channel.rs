use laravel::notification;
use serde::{Deserialize, Serialize};

use crate::{MessageFileRequest, MessageImageRequest, MessageTextRequest, RemoteFile, Waha};

/// The `waha` notification channel. Notifiables implement
/// `Receives<WahaChannel>`, whose route is the WhatsApp chat ID, like
/// `60123456789@c.us` for a person or `...@g.us` for a group. Returning
/// `None` skips the WhatsApp message for that notifiable.
///
/// ```rust,ignore
/// impl Receives<WahaChannel> for User {
///     fn route(&self) -> Option<String> {
///         self.phone.as_deref().map(laravel_waha::chat_id)
///     }
/// }
/// ```
#[derive(Clone, Copy)]
pub struct WahaChannel;

/// A WhatsApp message for the [`WahaChannel`]. Build it in a
/// `#[via(WahaChannel)]` method of your notification.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct WahaMessage {
    /// The message, or the caption when `file` is set.
    pub text: String,
    /// Attaches a file by URL. Images (`image/*`) are sent as photos,
    /// anything else as a document.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub file: Option<RemoteFile>,
    /// A connection from [`WahaConnections`](crate::WahaConnections). `None`
    /// uses the default connection.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connection: Option<String>,
    /// Overrides the connection's WAHA session.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session: Option<String>,
    /// Turns WhatsApp's link preview on or off for text messages. WAHA's
    /// default (on) applies when it is `None`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub link_preview: Option<bool>,
}

impl WahaMessage {
    /// A text message.
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            ..Default::default()
        }
    }

    /// Attaches a file by URL, with `text` as its caption.
    pub fn file(mut self, url: impl Into<String>, mimetype: impl Into<String>) -> Self {
        self.file = Some(RemoteFile {
            url: url.into(),
            mimetype: mimetype.into(),
            filename: None,
        });
        self
    }

    /// Sends through a named connection.
    pub fn connection(mut self, name: impl Into<String>) -> Self {
        self.connection = Some(name.into());
        self
    }

    /// Sends from another WAHA session.
    pub fn session(mut self, name: impl Into<String>) -> Self {
        self.session = Some(name.into());
        self
    }
}

#[notification::channel(name = "waha")]
impl WahaChannel {
    async fn send(chat_id: String, message: WahaMessage) -> laravel::Result<()> {
        let mut waha = laravel::resolve::<Waha>()
            .await?
            .connection(message.connection.as_deref().unwrap_or(""))?;
        if let Some(session) = &message.session {
            waha = waha.with_session(session);
        }

        match message.file {
            None => {
                waha.chatting()
                    .send_text(MessageTextRequest {
                        chat_id,
                        text: message.text,
                        link_preview: message.link_preview,
                        ..Default::default()
                    })
                    .await?;
            }
            Some(file) if file.mimetype.starts_with("image/") => {
                waha.chatting()
                    .send_image(MessageImageRequest {
                        chat_id,
                        file: serde_json::to_value(file)?,
                        caption: Some(message.text).filter(|text| !text.is_empty()),
                        ..Default::default()
                    })
                    .await?;
            }
            Some(file) => {
                waha.chatting()
                    .send_file(MessageFileRequest {
                        chat_id,
                        file: serde_json::to_value(file)?,
                        caption: Some(message.text).filter(|text| !text.is_empty()),
                        ..Default::default()
                    })
                    .await?;
            }
        }

        Ok(())
    }

    fn check(message: &WahaMessage) -> laravel::Result<()> {
        if message.text.trim().is_empty() && message.file.is_none() {
            return Err(laravel::abort_with(500, "a WhatsApp message needs text or a file"));
        }
        if message
            .file
            .as_ref()
            .is_some_and(|file| file.url.is_empty() || file.mimetype.is_empty())
        {
            return Err(laravel::abort_with(
                500,
                "a WhatsApp message's file needs a URL and a mimetype",
            ));
        }
        if message.text.chars().count() > 65_536 {
            return Err(laravel::abort_with(
                500,
                "a WhatsApp message holds at most 65,536 characters",
            ));
        }
        Ok(())
    }
}

/// Turns a phone number into a WhatsApp chat ID, dropping spaces, dashes,
/// brackets, and a leading `+`. `"+60 12-345 6789"` becomes
/// `"60123456789@c.us"`. A value that already has an `@` is returned as is.
pub fn chat_id(phone: &str) -> String {
    if phone.contains('@') {
        return phone.to_owned();
    }
    let digits: String = phone.chars().filter(char::is_ascii_digit).collect();
    if digits.is_empty() {
        digits
    } else {
        format!("{digits}@c.us")
    }
}
