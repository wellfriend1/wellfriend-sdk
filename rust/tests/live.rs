//! Live checks against the real API. Ignored by default; run with
//!
//! ```text
//! WELLFRIEND_API_KEY=... WELLFRIEND_FIXTURES=./fixtures cargo test --test live -- --ignored --nocapture
//! ```
//!
//! The fixtures directory needs `attention-is-all-you-need.pdf` (a real PDF that compresses)
//! and `jpeg-example-flower.jpg`.

use std::path::PathBuf;
use std::time::{Duration, Instant};

use wellfriend::{
    DocumentsListParams, Error, FileInput, RequestOptions, ResizeImageParams, Step, ToolId,
    ToolParameters, Wellfriend,
};

fn fixtures() -> PathBuf {
    PathBuf::from(std::env::var("WELLFRIEND_FIXTURES").unwrap_or_else(|_| "fixtures".into()))
}

fn out_dir() -> PathBuf {
    let dir = std::env::temp_dir().join(format!("wellfriend-live-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

#[tokio::test]
#[ignore = "calls the live API; needs WELLFRIEND_API_KEY"]
async fn live_tools() {
    // The test plan allows a few metered requests per minute, so wait out rate limits.
    let wf = Wellfriend::builder()
        .max_retries(12)
        .wait_timeout(Duration::from_secs(600))
        .build()
        .unwrap();
    let out = out_dir();

    // 1. Compress a real PDF to a file.
    let input = fixtures().join("attention-is-all-you-need.pdf");
    let before = std::fs::metadata(&input).unwrap().len();
    let started = Instant::now();
    let result = wf
        .tools()
        .compress_pdf(&input, None)
        .await
        .expect("compress-pdf");
    let target = out.join("attention.min.pdf");
    result.save(&target).await.unwrap();
    let after = std::fs::metadata(&target).unwrap().len();
    let head = std::fs::read(&target).unwrap();
    assert!(head.starts_with(b"%PDF-"), "the output is a PDF");
    assert!(
        head.windows(5).rev().take(2048).any(|w| w == b"%%EOF"),
        "the PDF is complete"
    );
    assert!(after < before, "{after} >= {before}");
    println!(
        "LIVE compress-pdf: {} -> {} bytes ({:.1}% smaller), operation {} {} in {:.1}s",
        before,
        after,
        100.0 * (before - after) as f64 / before as f64,
        result.operation.id,
        result.operation.state,
        started.elapsed().as_secs_f64()
    );
    let document_id = result
        .output()
        .and_then(|output| output.document_id.clone())
        .unwrap();

    // 2. An image tool.
    let started = Instant::now();
    let image = fixtures().join("jpeg-example-flower.jpg");
    let params = ResizeImageParams {
        mode: Some(wellfriend::ResizeImageMode::Percentage),
        percentage: Some(50.0),
        ..Default::default()
    };
    let resized = wf
        .tools()
        .resize_image(&image, Some(params))
        .await
        .expect("resize-image");
    let bytes = resized.bytes().await.unwrap();
    assert!(
        bytes.starts_with(&[0xFF, 0xD8, 0xFF]),
        "the output is a JPEG"
    );
    println!(
        "LIVE resize-image: {} -> {} bytes ({}), operation {} in {:.1}s",
        std::fs::metadata(&image).unwrap().len(),
        bytes.len(),
        resized.outputs[0].content_type,
        resized.operation.id,
        started.elapsed().as_secs_f64()
    );

    // 3. A list call.
    let page = wf
        .documents()
        .list(Some(DocumentsListParams {
            limit: Some(5),
            ..Default::default()
        }))
        .await
        .expect("documents.list");
    println!(
        "LIVE documents.list: {} items on the first page, has_more={}",
        page.items.len(),
        page.has_more()
    );
    assert!(!page.items.is_empty());

    // 4. A bad parameter is a validation error (on a stored document: nothing is uploaded).
    let bad = ToolParameters::new().set("profile", "bogus");
    let error = wf
        .tools()
        .run(
            ToolId::CompressPdf,
            FileInput::document(&document_id),
            Some(bad),
        )
        .await
        .unwrap_err();
    println!(
        "LIVE bad parameter: {:?} status={:?} code={:?} message={error}",
        std::mem::discriminant(&error),
        error.status(),
        error.code()
    );
    assert!(matches!(error, Error::Validation(_)), "{error:?}");
}

#[tokio::test]
#[ignore = "calls the live API; needs WELLFRIEND_API_KEY"]
async fn live_pipeline() {
    let wf = Wellfriend::builder().max_retries(12).build().unwrap();
    // A two-step pipeline on a real PDF: compress, then rotate every page.
    let input = fixtures().join("attention-is-all-you-need.pdf");
    let started = Instant::now();
    let pipeline = wf
        .pipeline([Step::compress_pdf(None), Step::rotate_pdf(None)])
        .with_options(RequestOptions::new().wait_timeout(Duration::from_secs(300)));
    let result = match pipeline.run(&input).await {
        Ok(result) => result,
        Err(error) => panic!(
            "LIVE pipeline failed after {:.1}s: {error:?}",
            started.elapsed().as_secs_f64()
        ),
    };
    let target = out_dir().join("attention.min.rotated.pdf");
    result.save(&target).await.unwrap();
    let bytes = std::fs::read(&target).unwrap();
    assert!(bytes.starts_with(b"%PDF-"), "the output is a PDF");
    assert_eq!(result.operation.tool_id, ToolId::RotatePdf);
    println!(
        "LIVE pipeline compress-pdf -> rotate-pdf: {} -> {} bytes, last operation {} {} (source {:?}) in {:.1}s",
        std::fs::metadata(&input).unwrap().len(),
        bytes.len(),
        result.operation.id,
        result.operation.state,
        result.operation.source,
        started.elapsed().as_secs_f64()
    );
}
