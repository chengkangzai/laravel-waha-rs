//! Read-only checks against a real WAHA server. They decode real payloads into
//! the generated types and never send a message:
//!
//! ```shell
//! WAHA_LIVE_URL=https://waha.example.com WAHA_LIVE_KEY=... WAHA_LIVE_SESSION=default \
//!     cargo test --test live -- --ignored --nocapture
//! ```

use laravel::testing::prelude::*;
use laravel_waha::{ChatsGetChatMessagesParams, ChatsGetChatsOverviewParams, Waha, WahaServiceProvider};

fn create() -> Application {
    let var = |name: &str| std::env::var(name).unwrap_or_default();
    Application::configure()
        .for_testing(env!("CARGO_MANIFEST_DIR"))
        .with_envs([
            ("WAHA_BASE_URL", var("WAHA_LIVE_URL")),
            ("WAHA_API_KEY", var("WAHA_LIVE_KEY")),
            ("WAHA_SESSION", var("WAHA_LIVE_SESSION")),
        ])
        .with_providers(|providers| {
            providers.add(WahaServiceProvider);
        })
        .create()
}

#[laravel::test(app = create)]
#[ignore = "needs a real WAHA server: set WAHA_LIVE_URL and run with --ignored"]
async fn live_read_only_endpoints_decode(_app: Application) -> laravel::Result<()> {
    let waha = laravel::resolve::<Waha>().await?;

    let sessions = waha.sessions().list(Default::default()).await?;
    println!("sessions().list: {} sessions", sessions.len());

    let session = waha.sessions().get(Default::default()).await?;
    println!("sessions().get: {}", session.status);

    let me = waha.sessions().get_me().await?;
    println!("sessions().get_me: has id = {}", !me.id.is_empty());

    waha.profile().get_my_profile().await?;
    println!("profile().get_my_profile: decoded");

    let chats = waha
        .chats()
        .get_chats_overview(ChatsGetChatsOverviewParams {
            limit: Some(3),
            ..Default::default()
        })
        .await?;
    println!("chats().get_chats_overview: {} chats", chats.len());

    if let Some(chat) = chats.first() {
        let messages = waha
            .chats()
            .get_chat_messages(
                &chat.id,
                ChatsGetChatMessagesParams {
                    limit: Some(3),
                    download_media: Some(false),
                    ..Default::default()
                },
            )
            .await?;
        println!("chats().get_chat_messages: {} messages", messages.len());
        assert!(
            messages.iter().all(|message| !message.id.is_empty()),
            "a message decoded without an id"
        );
    }

    let labels = waha.labels().get_all().await?;
    println!("labels().get_all: {} labels", labels.len());

    let groups = waha.groups().get_groups_count().await?;
    println!("groups().get_groups_count: {}", groups.count);

    let environment = waha.observability().get().await?;
    println!("observability().get: WAHA {}", environment.version);

    Ok(())
}
