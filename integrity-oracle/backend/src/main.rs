//! Binary entrypoint (`oracle-backend`, per `Cargo.toml`'s `[[bin]]`). Boots real
//! infrastructure connections (Postgres, Redis, an on-chain RPC client) and starts the
//! real Axum server — no mocked dependency has a code path here.

use std::sync::Arc;

use backend::chain::ChainClient;
use backend::config::Config;
use backend::otlp::{
    LogsServiceServer, MetricsServiceServer, OtlpLogsService, OtlpMetricsService, OtlpTraceService,
    TraceServiceServer,
};
use backend::stream::CHANNEL_CAPACITY;
use backend::{db, AppState};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()))
        .init();

    backend::verification::warn_about_dev_overrides_at_startup();

    let config = Config::from_env().map_err(|e| anyhow::anyhow!(e))?;
    tracing::info!(bind_addr = %config.bind_addr, rpc_url = %backend::transport_security::redact_url(&config.rpc_url), "starting oracle-backend");

    let pool = db::create_pool(&config.database_url).await?;
    db::run_migrations(&pool).await?;
    tracing::info!("database migrations applied");

    // Redis is optional: it only shares rate-limit counters. Its absence must not keep the
    // Oracle from serving (the 2026-11-07 outage), so start-up waits at most 10s for it.
    let rate_limiter = match config.redis_url.as_deref() {
        Some(url) => match backend::ratelimit::connect_redis(url, std::time::Duration::from_secs(10)).await {
            Some(manager) => {
                tracing::info!("redis connected; rate limits are shared");
                backend::ratelimit::RateLimiter::with_redis(manager)
            }
            None => backend::ratelimit::RateLimiter::local_only(),
        },
        None => {
            tracing::warn!("REDIS_URL not set; rate limits are per-process");
            backend::ratelimit::RateLimiter::local_only()
        }
    };

    let chain = ChainClient::connect(&config.rpc_url, &config.deployments_file).await?;
    tracing::info!(deployments_file = %config.deployments_file.display(), "chain client connected");

    let bind_addr = config.bind_addr.clone();
    let otlp_grpc_addr = config.otlp_grpc_addr.clone();
    let (telemetry_tx, _) = tokio::sync::broadcast::channel(CHANNEL_CAPACITY);
    let state = AppState {
        pool,
        rate_limiter,
        chain,
        config: Arc::new(config),
        telemetry_tx,
    };

    let app = backend::build_router(state.clone());

    let listener = tokio::net::TcpListener::bind(&bind_addr).await?;
    tracing::info!(bind_addr = %bind_addr, "listening");

    let otlp_addr: std::net::SocketAddr = otlp_grpc_addr.parse()?;
    tracing::info!(otlp_grpc_addr = %otlp_addr, "otlp grpc receiver listening");
    // Shield's OTLP exporter can legitimately emit a dense batch slightly above
    // tonic's 4 MiB default when a backlog drains. Keep the receiver bounded,
    // but large enough to accept the configured SDK batch without turning a
    // reachable receiver into a misleading DEADLINE_EXCEEDED failure.
    const OTLP_MAX_DECODING_MESSAGE_BYTES: usize = 16 * 1024 * 1024;
    // OTLP/gRPC TLS: with OTLP_TLS_CERT_FILE/KEY set the receiver serves TLS;
    // in production a non-loopback plaintext bind is refused outright.
    let otlp_tls = match (&state.config.otlp_tls_cert_file, &state.config.otlp_tls_key_file) {
        (Some(cert), Some(key)) => Some(tonic::transport::ServerTlsConfig::new().identity(
            tonic::transport::Identity::from_pem(std::fs::read(cert)?, std::fs::read(key)?),
        )),
        (None, None) => {
            if backend::transport_security::is_production_env() && !otlp_addr.ip().is_loopback() {
                anyhow::bail!(
                    "refusing plaintext OTLP/gRPC on non-loopback {otlp_addr} in production; \
                     set OTLP_TLS_CERT_FILE/OTLP_TLS_KEY_FILE or bind loopback behind a TLS proxy"
                );
            }
            None
        }
        _ => anyhow::bail!("OTLP_TLS_CERT_FILE and OTLP_TLS_KEY_FILE must be set together"),
    };
    let mut otlp_builder = tonic::transport::Server::builder();
    if let Some(tls) = otlp_tls {
        otlp_builder = otlp_builder.tls_config(tls)?;
    }
    let otlp_server = otlp_builder
        .add_service(
            TraceServiceServer::new(OtlpTraceService::new(state.clone()))
                .max_decoding_message_size(OTLP_MAX_DECODING_MESSAGE_BYTES),
        )
        .add_service(
            MetricsServiceServer::new(OtlpMetricsService::new(state.clone()))
                .max_decoding_message_size(OTLP_MAX_DECODING_MESSAGE_BYTES),
        )
        .add_service(
            LogsServiceServer::new(OtlpLogsService::new(state))
                .max_decoding_message_size(OTLP_MAX_DECODING_MESSAGE_BYTES),
        )
        .serve_with_shutdown(otlp_addr, shutdown_signal());

    tokio::try_join!(
        async { axum::serve(listener, app.into_make_service_with_connect_info::<std::net::SocketAddr>()).with_graceful_shutdown(shutdown_signal()).await.map_err(anyhow::Error::from) },
        async { otlp_server.await.map_err(anyhow::Error::from) },
    )?;

    Ok(())
}

async fn shutdown_signal() {
    let ctrl_c = async {
        tokio::signal::ctrl_c().await.expect("failed to install Ctrl+C handler");
    };

    #[cfg(unix)]
    let terminate = async {
        tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            .expect("failed to install SIGTERM handler")
            .recv()
            .await;
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
    tracing::info!("shutdown signal received");
}
