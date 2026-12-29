use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;

use serde_json::Value;
use tokio::io::AsyncWriteExt;
use tracing::warn;

use crate::metrics::Metrics;

/// Append a redacted 400001 diagnostic snapshot asynchronously without blocking request latency.
pub fn spawn_write_diag(dir: PathBuf, record: Value, metrics: Arc<Metrics>) {
    tokio::spawn(async move {
        if let Err(err) = write_diag_inner(&dir, &record).await {
            warn!(error = %err, dir = %dir.display(), "failed to write 400001 diag snapshot");
        } else {
            metrics.ev_diag_written.fetch_add(1, Ordering::Relaxed);
        }
    });
}

async fn write_diag_inner(dir: &PathBuf, record: &Value) -> std::io::Result<()> {
    tokio::fs::create_dir_all(dir).await?;
    let day = chrono::Utc::now()
        .with_timezone(&chrono::FixedOffset::east_opt(8 * 3600).unwrap())
        .format("%Y-%m-%d")
        .to_string();
    let path = dir.join(format!("maas-400001-{day}.jsonl"));
    let mut line = serde_json::to_vec(record)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    line.push(b'\n');

    let mut file = tokio::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
        .await?;
    file.write_all(&line).await?;
    Ok(())
}
