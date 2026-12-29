use tokio::net::TcpListener;
use tracing::info;
use tracing_subscriber::EnvFilter;

use fjd_maas_egress::config::Config;
use fjd_maas_egress::proxy::{build_router, AppState};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .init();

    let cfg = Config::from_env();
    let listen_addr = cfg.listen_addr.clone();
    info!(
        listen = %cfg.listen_addr,
        upstream = %cfg.upstream_base_url,
        tokenizer_path = %cfg.tokenizer_path.display(),
        adapter_enabled = cfg.adapter_enabled,
        tokenizer_enabled = cfg.tokenizer_enabled,
        cache_max_entries = cfg.token_cache_max_entries,
        "starting fjd-maas-egress"
    );

    let state = AppState::build(cfg)?;
    let app = build_router(state);

    let listener = TcpListener::bind(&listen_addr).await?;
    info!(addr = %listener.local_addr()?, "fjd-maas-egress listening");

    axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await?;

    info!("fjd-maas-egress shutdown complete");
    Ok(())
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };

    #[cfg(unix)]
    let terminate = async {
        use tokio::signal::unix::{signal, SignalKind};
        if let Ok(mut sig) = signal(SignalKind::terminate()) {
            sig.recv().await;
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}
