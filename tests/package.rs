use laravel::foundation::ApplicationBuilder;
use laravel::http::client;
use laravel::notification;
use laravel::notification::Receives;
use laravel::testing::prelude::*;
use laravel_waha::{
    ChatsGetChatsParams, Connection, Error, MessageTextRequest, Waha, WahaChannel, WahaConnections, WahaMessage,
    WahaServiceProvider, chat_id,
};
use serde_json::json;

fn configure() -> ApplicationBuilder {
    Application::configure()
        .for_testing(env!("CARGO_MANIFEST_DIR"))
        .with_envs([("WAHA_BASE_URL", "https://waha.test"), ("WAHA_API_KEY", "secret")])
        .with_providers(|providers| {
            providers.add(WahaServiceProvider);
        })
}

fn create() -> Application {
    configure().create()
}

#[laravel::test(app = create)]
async fn send_text_posts_with_the_key_and_default_session(_app: Application) -> laravel::Result<()> {
    let http = client::fake()
        .with("waha.test/api/sendText", json!({ "id": "true_60123@c.us_ABC" }))
        .prevent_stray_requests();

    let waha = laravel::resolve::<Waha>().await?;
    let message = waha
        .chatting()
        .send_text(MessageTextRequest {
            chat_id: "60123456789@c.us".into(),
            text: "Hello".into(),
            ..Default::default()
        })
        .await?;

    assert_eq!(message.id, "true_60123@c.us_ABC");
    http.assert_sent(|request| {
        request.method() == laravel::http::Method::POST
            && request.url() == "https://waha.test/api/sendText"
            && request.has_header("x-api-key", "secret")
            && request.data()["chatId"] == "60123456789@c.us"
            && request.data()["text"] == "Hello"
            && request.data()["session"] == "default"
    });

    Ok(())
}

fn create_with_main_session() -> Application {
    configure().with_envs([("WAHA_SESSION", "main")]).create()
}

#[laravel::test(app = create_with_main_session)]
async fn path_session_comes_from_the_client_and_can_be_overridden(_app: Application) -> laravel::Result<()> {
    let http = client::fake().with("waha.test/*", json!({ "name": "x", "status": "WORKING" }));

    let waha = laravel::resolve::<Waha>().await?;
    waha.sessions().start().await?;
    waha.with_session("sales").sessions().stop().await?;

    http.assert_sent(|request| request.url() == "https://waha.test/api/sessions/main/start");
    http.assert_sent(|request| request.url() == "https://waha.test/api/sessions/sales/stop");

    Ok(())
}

#[laravel::test(app = create)]
async fn query_parameters_are_encoded(_app: Application) -> laravel::Result<()> {
    let http = client::fake().with("waha.test/*", json!([]));

    let waha = laravel::resolve::<Waha>().await?;
    waha.chats()
        .get_chats(ChatsGetChatsParams {
            limit: Some(20),
            sort_by: Some("conversationTimestamp".into()),
            ..Default::default()
        })
        .await?;

    http.assert_sent(|request| {
        request.url().starts_with("https://waha.test/api/default/chats?")
            && request.url().contains("limit=20")
            && request.url().contains("sortBy=conversationTimestamp")
    });

    Ok(())
}

#[laravel::test(app = create)]
async fn path_parameters_are_escaped(_app: Application) -> laravel::Result<()> {
    let http = client::fake().with("waha.test/*", 200);

    let waha = laravel::resolve::<Waha>().await?;
    waha.chats().delete_chat("../admin").await?;

    http.assert_sent(|request| request.url() == "https://waha.test/api/default/chats/..%2Fadmin");

    Ok(())
}

#[laravel::test(app = create)]
async fn failed_statuses_are_errors(_app: Application) -> laravel::Result<()> {
    let _http = client::fake().with(
        "waha.test/*",
        client::response()
            .status(404)
            .json(json!({ "message": "Session not found" })),
    );

    let waha = laravel::resolve::<Waha>().await?;
    match waha.sessions().start().await {
        Err(Error::Http(client::Error::Status(response))) => assert_eq!(response.status(), 404),
        other => panic!("expected a 404 status error, got {other:?}"),
    }

    Ok(())
}

fn create_with_marketing_connection() -> Application {
    configure()
        .with_config(|config, _| {
            config.section_mut::<WahaConnections>().0.insert(
                "marketing".into(),
                Connection {
                    base_url: "https://waha-2.test/".into(),
                    session: Some("promo".into()),
                    ..Default::default()
                },
            );
        })
        .create()
}

#[laravel::test(app = create_with_marketing_connection)]
async fn named_connections_use_their_own_host_key_and_session(_app: Application) -> laravel::Result<()> {
    let http = client::fake().with("*", json!({}));

    let waha = laravel::resolve::<Waha>().await?;
    waha.connection("marketing")?
        .chatting()
        .send_text(MessageTextRequest {
            chat_id: "1@c.us".into(),
            text: "hi".into(),
            ..Default::default()
        })
        .await?;

    http.assert_sent(|request| {
        request.url() == "https://waha-2.test/api/sendText"
            && request.has_header("x-api-key", "secret")
            && request.data()["session"] == "promo"
    });
    assert!(matches!(waha.connection("missing"), Err(Error::UnknownConnection(_))));

    Ok(())
}

#[laravel::test]
async fn an_invalid_base_url_stops_the_application_from_booting() {
    let error = configure()
        .with_envs([("WAHA_BASE_URL", "waha.test")])
        .create()
        .boot()
        .await
        .expect_err("booting should fail")
        .to_string();

    assert!(error.contains("isn't an http(s) URL"), "{error}");
}

fn create_without_base_url() -> Application {
    configure().with_envs([("WAHA_BASE_URL", "")]).create()
}

#[laravel::test(app = create_without_base_url)]
async fn requests_fail_clearly_without_a_base_url(_app: Application) -> laravel::Result<()> {
    let waha = laravel::resolve::<Waha>().await?;
    assert!(matches!(waha.sessions().start().await, Err(Error::NotConfigured)));

    Ok(())
}

struct User {
    phone: Option<String>,
}

impl Receives<WahaChannel> for User {
    fn route(&self) -> Option<String> {
        self.phone.as_deref().map(chat_id)
    }
}

struct OrderShipped {
    invoice_url: Option<String>,
}

#[notification]
impl OrderShipped {
    #[via(WahaChannel)]
    fn whatsapp(&self, _user: &User) -> WahaMessage {
        let message = WahaMessage::new("Your order has shipped.");
        match &self.invoice_url {
            Some(url) => message.file(url, "application/pdf"),
            None => message,
        }
    }
}

#[laravel::test(app = create)]
async fn the_notification_channel_sends_a_whatsapp_message(_app: Application) -> laravel::Result<()> {
    let http = client::fake().with("waha.test/*", json!({}));

    notification::to(&User {
        phone: Some("+60 12-345 6789".into()),
    })
    .send(OrderShipped { invoice_url: None })
    .await?;
    notification::to(&User {
        phone: Some("60111".into()),
    })
    .send(OrderShipped {
        invoice_url: Some("https://example.com/invoice.pdf".into()),
    })
    .await?;
    // A user without a phone number gets no WhatsApp message.
    notification::to(&User { phone: None })
        .send(OrderShipped { invoice_url: None })
        .await?;

    http.assert_sent(|request| {
        request.url() == "https://waha.test/api/sendText"
            && request.data()["chatId"] == "60123456789@c.us"
            && request.data()["text"] == "Your order has shipped."
    });
    http.assert_sent(|request| {
        request.url() == "https://waha.test/api/sendFile"
            && request.data()["caption"] == "Your order has shipped."
            && request.data()["file"]["url"] == "https://example.com/invoice.pdf"
    });
    http.assert_sent_count(2);

    Ok(())
}

#[test]
fn chat_ids_are_built_from_phone_numbers() {
    assert_eq!(chat_id("+60 12-345 6789"), "60123456789@c.us");
    assert_eq!(chat_id("120363@g.us"), "120363@g.us");
    assert_eq!(chat_id(""), "");
}
