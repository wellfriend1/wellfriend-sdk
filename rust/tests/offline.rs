//! Offline tests against a local mock server: retries and idempotency, errors, uploads,
//! downloads, waiting, pagination and webhook verification.

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use futures_util::TryStreamExt;
use serde_json::{json, Value};
use wellfriend::{
    DocumentsListParams, Error, FileInput, RequestOptions, Step, ToolId, ToolParameters,
    WebhookEventData, WebhookVerifier, Wellfriend,
};
use wiremock::matchers::{header, header_exists, method, path, query_param};
use wiremock::{Mock, MockServer, Request, ResponseTemplate};

fn client(server: &MockServer) -> Wellfriend {
    Wellfriend::builder()
        .api_key("wf_v2_test_offline")
        .base_url(format!("{}/v2", server.uri()))
        .max_retries(2)
        .build()
        .unwrap()
}

fn operation(state: &str) -> Value {
    let mut operation = json!({
        "id": "WF-JOB-1", "toolId": "compress-pdf", "state": state, "documentId": "doc_in",
        "inputVersionId": "ver_in", "parameters": {"profile": "medium"}, "result": {}, "createdAt": "2026-11-24T08:00:00.000Z"
    });
    if state == "completed" {
        operation["outputDocumentId"] = json!("doc_in");
        operation["outputVersionId"] = json!("ver_out");
        operation["outputKind"] = json!("version");
        operation["result"] =
            json!({"fileName": "compressed.pdf", "mimeType": "application/pdf", "sizeBytes": 9});
    }
    if state == "failed" {
        operation["errorCode"] = json!("PDF_DANGEROUS_CONTENT");
        operation["errorMessage"] =
            json!("This PDF contains active or external actions that cannot be processed safely.");
    }
    operation
}

fn error_body(code: &str, message: &str) -> Value {
    json!({"error": {"code": code, "message": message, "referenceId": "ref_123", "retryable": false}})
}

fn transient_body(code: &str) -> Value {
    json!({"error": {"code": code, "message": "Try again shortly.", "referenceId": "ref_123", "retryable": true}})
}

async fn requests_to(server: &MockServer, http_method: &str, route: &str) -> Vec<Request> {
    server
        .received_requests()
        .await
        .unwrap_or_default()
        .into_iter()
        .filter(|request| request.method.as_str() == http_method && request.url.path() == route)
        .collect()
}

fn temp_path(name: &str) -> std::path::PathBuf {
    let unique = format!(
        "{}-{}-{name}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    );
    std::env::temp_dir().join(format!("wellfriend-sdk-test-{unique}"))
}

// ----------------------------------------------------------------------------------------------
// Retries and idempotency
// ----------------------------------------------------------------------------------------------

#[tokio::test]
async fn retries_server_errors_with_the_same_idempotency_key() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(
            ResponseTemplate::new(503)
                .set_body_json(transient_body("PLATFORM_TEMPORARILY_UNAVAILABLE")),
        )
        .up_to_n_times(2)
        .with_priority(1)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(
            ResponseTemplate::new(202)
                .set_body_json(json!({"operation": operation("queued"), "accepted": true})),
        )
        .with_priority(2)
        .mount(&server)
        .await;

    let started = client(&server)
        .tools()
        .start(ToolId::CompressPdf, FileInput::document("doc_in"), None)
        .await
        .unwrap();
    assert_eq!(started.id, "WF-JOB-1");

    let sent = requests_to(&server, "POST", "/v2/document-operations").await;
    assert_eq!(sent.len(), 3, "two retries after two 503s");
    let keys: Vec<String> = sent
        .iter()
        .map(|request| {
            request
                .headers
                .get("idempotency-key")
                .unwrap()
                .to_str()
                .unwrap()
                .to_owned()
        })
        .collect();
    assert!(
        keys.iter().all(|key| key == &keys[0]),
        "every attempt reuses one key: {keys:?}"
    );
    for request in &sent {
        let body: Value = serde_json::from_slice(&request.body).unwrap();
        assert_eq!(body["idempotencyKey"], keys[0]);
        assert_eq!(body["toolId"], "compress-pdf");
        assert_eq!(body["documentId"], "doc_in");
    }
    let agent = sent[0].headers.get("user-agent").unwrap().to_str().unwrap();
    assert!(
        agent.starts_with("wellfriend-sdk-rust/1.0.0 rustc/"),
        "{agent}"
    );
}

#[tokio::test]
async fn an_explicit_idempotency_key_is_sent_as_given() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .and(header("idempotency-key", "my-key-0001"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(json!({"operation": operation("queued"), "accepted": false})),
        )
        .mount(&server)
        .await;
    let tools = client(&server)
        .tools()
        .with_options(RequestOptions::new().idempotency_key("my-key-0001"));
    tools
        .start("compress-pdf", FileInput::document("doc_in"), None)
        .await
        .unwrap();
    let body: Value = serde_json::from_slice(
        &requests_to(&server, "POST", "/v2/document-operations").await[0].body,
    )
    .unwrap();
    assert_eq!(body["idempotencyKey"], "my-key-0001");
}

#[tokio::test]
async fn honours_retry_after_on_429() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/v2/documents"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("retry-after", "1")
                .set_body_json(transient_body("RATE_LIMITED")),
        )
        .up_to_n_times(1)
        .with_priority(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/documents"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(json!({"items": [], "nextCursor": null})),
        )
        .with_priority(2)
        .mount(&server)
        .await;
    let started = Instant::now();
    let page = client(&server).documents().list(None).await.unwrap();
    assert!(page.items.is_empty() && !page.has_more());
    assert!(
        started.elapsed() >= Duration::from_secs(1),
        "waited {:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn does_not_retry_errors_the_api_marks_final() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/v2/documents"))
        .respond_with(ResponseTemplate::new(429).set_body_json(error_body(
            "API_REQUEST_UNITS_EXHAUSTED",
            "The developer API request-unit balance is exhausted.",
        )))
        .mount(&server)
        .await;
    let error = client(&server).documents().list(None).await.unwrap_err();
    assert!(matches!(error, Error::RateLimit(_)), "{error:?}");
    assert_eq!(error.code(), Some("API_REQUEST_UNITS_EXHAUSTED"));
    assert_eq!(requests_to(&server, "GET", "/v2/documents").await.len(), 1);
}

#[tokio::test]
async fn does_not_retry_writes_without_an_idempotency_key() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/quote"))
        .respond_with(
            ResponseTemplate::new(503)
                .set_body_json(error_body("PLATFORM_TEMPORARILY_UNAVAILABLE", "Down.")),
        )
        .mount(&server)
        .await;
    let error = client(&server)
        .quote(ToolId::CompressPdf, None)
        .await
        .unwrap_err();
    assert!(matches!(error, Error::Server(_)), "{error:?}");
    assert_eq!(requests_to(&server, "POST", "/v2/quote").await.len(), 1);
}

// ----------------------------------------------------------------------------------------------
// Errors
// ----------------------------------------------------------------------------------------------

#[tokio::test]
async fn maps_statuses_to_error_variants() {
    let server = MockServer::start().await;
    let cases = [
        ("doc_400", 400, "DOCUMENT_QUERY_INVALID"),
        ("doc_401", 401, "API_KEY_INVALID"),
        ("doc_403", 403, "API_SCOPE_REQUIRED"),
        ("doc_404", 404, "DOCUMENT_NOT_FOUND"),
        ("doc_409", 409, "CONFLICT"),
        ("doc_413", 413, "DOCUMENT_SIZE_INVALID"),
        ("doc_422", 422, "OPERATION_INPUT_UNSUPPORTED"),
    ];
    for (id, status, code) in cases {
        Mock::given(method("GET"))
            .and(path(format!("/v2/documents/{id}")))
            .respond_with(
                ResponseTemplate::new(status)
                    .set_body_json(error_body(code, "Something is wrong.")),
            )
            .mount(&server)
            .await;
    }
    let wf = client(&server);
    for (id, status, code) in cases {
        let error = wf.documents().get(id).await.unwrap_err();
        assert_eq!(error.status(), Some(status));
        assert_eq!(error.code(), Some(code));
        assert_eq!(error.reference_id(), Some("ref_123"));
        assert_eq!(error.to_string(), "Something is wrong. (reference ref_123)");
        let expected = match status {
            400 => matches!(error, Error::BadRequest(_)),
            401 => matches!(error, Error::Authentication(_)),
            403 => matches!(error, Error::PermissionDenied(_)),
            404 => matches!(error, Error::NotFound(_)),
            409 => matches!(error, Error::Conflict(_)),
            413 => matches!(error, Error::Api(_)),
            422 => matches!(error, Error::Validation(_)),
            _ => false,
        };
        assert!(expected, "{status} gave {error:?}");
    }
}

#[tokio::test]
async fn an_invalid_tool_parameter_is_a_validation_error() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(ResponseTemplate::new(400).set_body_json(error_body(
            "OPERATION_INPUT_INVALID",
            "document operation parameters are invalid: parameters.profile must be one of best, medium, aggressive_lossless, aggressive_max",
        )))
        .mount(&server)
        .await;
    let params = ToolParameters::new().set("profile", "bogus");
    let error = client(&server)
        .tools()
        .run(
            ToolId::CompressPdf,
            FileInput::document("doc_in"),
            Some(params),
        )
        .await
        .unwrap_err();
    assert!(matches!(error, Error::Validation(_)), "{error:?}");
    assert!(!error.is_retryable());
}

#[tokio::test]
async fn a_missing_key_fails_before_any_request() {
    let server = MockServer::start().await;
    std::env::remove_var("WELLFRIEND_API_KEY");
    let wf = Wellfriend::builder()
        .base_url(format!("{}/v2", server.uri()))
        .build()
        .unwrap();
    let error = wf.documents().list(None).await.unwrap_err();
    assert!(matches!(error, Error::Authentication(_)));
    assert!(error
        .to_string()
        .contains("https://wellfriend.dev/dashboard/developer-api/keys"));
    assert!(server.received_requests().await.unwrap().is_empty());
}

#[tokio::test]
async fn a_non_json_error_body_still_gives_a_useful_error() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/v2/documents/doc_1"))
        .respond_with(ResponseTemplate::new(403).set_body_string("<html>blocked</html>"))
        .mount(&server)
        .await;
    let error = client(&server).documents().get("doc_1").await.unwrap_err();
    assert!(matches!(error, Error::PermissionDenied(_)));
    assert_eq!(error.code(), Some("HTTP_403"));
}

// ----------------------------------------------------------------------------------------------
// Uploads
// ----------------------------------------------------------------------------------------------

#[tokio::test]
async fn small_files_stream_in_one_request_with_their_own_content_type() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/documents"))
        .and(header("content-type", "image/png"))
        .and(header("x-wellfriend-filename", "logo.png"))
        .and(header("content-length", "8"))
        .and(header_exists("idempotency-key"))
        .respond_with(ResponseTemplate::new(201).set_body_json(json!({
            "document": {"id": "doc_png", "title": "logo.png", "currentVersion": {"id": "ver_png", "versionNumber": 1, "mimeType": "image/png", "sizeBytes": "8"}},
            "created": true
        })))
        .mount(&server)
        .await;
    let file = temp_path("logo.png");
    tokio::fs::write(&file, b"\x89PNG....").await.unwrap();
    let document = client(&server)
        .documents()
        .create(FileInput::path(&file).with_filename("logo.png"))
        .await
        .unwrap();
    assert_eq!(document.id, "doc_png");
    assert_eq!(document.current_version.unwrap().size_bytes, Some(8));
    let _ = tokio::fs::remove_file(&file).await;
}

#[tokio::test]
async fn large_files_use_the_resumable_upload_and_retry_failed_parts() {
    let server = MockServer::start().await;
    let upload = |received: Value| {
        json!({
            "uploadId": "upl_1", "status": "uploading", "filename": "big.pdf", "contentType": "application/pdf", "sizeBytes": 25,
            "partSizeBytes": 10, "partCount": 3, "receivedParts": received, "expiresAt": "2026-11-25T00:00:00Z"
        })
    };
    Mock::given(method("POST"))
        .and(path("/v2/uploads"))
        .and(header_exists("idempotency-key"))
        .respond_with(ResponseTemplate::new(200).set_body_json(upload(json!([]))))
        .mount(&server)
        .await;
    Mock::given(method("PUT"))
        .and(path("/v2/uploads/upl_1/parts/1"))
        .respond_with(
            ResponseTemplate::new(500).set_body_json(transient_body("UPLOAD_STORAGE_UNAVAILABLE")),
        )
        .up_to_n_times(1)
        .with_priority(1)
        .mount(&server)
        .await;
    Mock::given(method("PUT"))
        .respond_with(|request: &Request| {
            let index: i64 = request.url.path().rsplit('/').next().unwrap().parse().unwrap();
            ResponseTemplate::new(200).set_body_json(json!({"uploadId": "upl_1", "partIndex": index, "sizeBytes": request.body.len(), "sha256": "x", "alreadyReceived": false}))
        })
        .with_priority(2)
        .mount(&server)
        .await;
    Mock::given(method("POST"))
        .and(path("/v2/uploads/upl_1/complete"))
        .respond_with(ResponseTemplate::new(202).set_body_json(json!({
            "uploadId": "upl_1", "status": "processing", "filename": "big.pdf", "contentType": "application/pdf", "sizeBytes": 25,
            "partSizeBytes": 10, "partCount": 3, "receivedParts": [0, 1, 2], "expiresAt": "2026-11-25T00:00:00Z"
        })))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/uploads/upl_1"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({
            "uploadId": "upl_1", "status": "completed", "filename": "big.pdf", "contentType": "application/pdf", "sizeBytes": 25,
            "partSizeBytes": 10, "partCount": 3, "receivedParts": [0, 1, 2], "documentId": "doc_big", "versionId": "ver_big",
            "expiresAt": "2026-11-25T00:00:00Z"
        })))
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/documents/doc_big"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(json!({"document": {"id": "doc_big", "title": "big.pdf"}})),
        )
        .mount(&server)
        .await;

    let wf = Wellfriend::builder()
        .api_key("k")
        .base_url(format!("{}/v2", server.uri()))
        .upload_threshold(10)
        .build()
        .unwrap();
    let content = b"%PDF-1.7 0123456789abcdef".to_vec();
    assert_eq!(content.len(), 25);
    let file = temp_path("big.pdf");
    tokio::fs::write(&file, &content).await.unwrap();
    let document = wf.documents().create(&file).await.unwrap();
    assert_eq!(document.id, "doc_big");

    let create: Value =
        serde_json::from_slice(&requests_to(&server, "POST", "/v2/uploads").await[0].body).unwrap();
    assert_eq!(create["sizeBytes"], 25);
    assert_eq!(create["contentType"], "application/pdf");
    let parts: Vec<Request> = server
        .received_requests()
        .await
        .unwrap()
        .into_iter()
        .filter(|r| r.method.as_str() == "PUT")
        .collect();
    assert_eq!(parts.len(), 4, "three parts, one of them sent twice");
    let mut assembled = vec![Vec::new(); 3];
    for part in &parts {
        let index: usize = part.url.path().rsplit('/').next().unwrap().parse().unwrap();
        assert!(part.headers.get("x-part-sha256").is_some());
        assembled[index] = part.body.clone();
    }
    assert_eq!(assembled.concat(), content);
    assert_eq!(assembled[2].len(), 5, "the last part holds the remainder");
    let _ = tokio::fs::remove_file(&file).await;
}

// ----------------------------------------------------------------------------------------------
// Tool runs: wait success, failure and timeout; streaming download
// ----------------------------------------------------------------------------------------------

async fn mount_tool_run(server: &MockServer, final_state: &str, polls_before: u64) {
    Mock::given(method("POST"))
        .and(path("/v2/documents"))
        .respond_with(ResponseTemplate::new(201).set_body_json(json!({
            "document": {"id": "doc_in", "title": "in.pdf", "currentVersion": {"id": "ver_in"}}, "created": true
        })))
        .mount(server)
        .await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(
            ResponseTemplate::new(202)
                .set_body_json(json!({"operation": operation("queued"), "accepted": true})),
        )
        .mount(server)
        .await;
    if polls_before > 0 {
        Mock::given(method("GET"))
            .and(path("/v2/document-operations/WF-JOB-1"))
            .respond_with(
                ResponseTemplate::new(200)
                    .set_body_json(json!({"operation": operation("running")})),
            )
            .up_to_n_times(polls_before)
            .with_priority(1)
            .mount(server)
            .await;
    }
    Mock::given(method("GET"))
        .and(path("/v2/document-operations/WF-JOB-1"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(json!({"operation": operation(final_state)})),
        )
        .with_priority(2)
        .mount(server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/document-operations/WF-JOB-1/outputs"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"operationId": "WF-JOB-1", "outputs": [
            {"index": 0, "documentId": "doc_in", "versionId": "ver_out", "name": "in.pdf", "mimeType": "application/pdf", "sizeBytes": 9}
        ]})))
        .mount(server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/documents/doc_in/versions/ver_out/content"))
        .respond_with(
            ResponseTemplate::new(200)
                .insert_header("content-type", "application/pdf")
                .insert_header(
                    "content-disposition",
                    "attachment; filename=\"in.pdf\"; filename*=UTF-8''in.pdf",
                )
                .set_body_bytes(b"%PDF-mini".to_vec()),
        )
        .mount(server)
        .await;
}

#[tokio::test]
async fn a_tool_run_waits_and_streams_the_result_to_disk() {
    let server = MockServer::start().await;
    mount_tool_run(&server, "completed", 2).await;
    let input = temp_path("in.pdf");
    tokio::fs::write(&input, b"%PDF-1.7 input").await.unwrap();
    let output = temp_path("out.pdf");

    let result = client(&server)
        .tools()
        .compress_pdf(&input, None)
        .await
        .unwrap();
    assert_eq!(
        result.operation.state,
        wellfriend::OperationState::Completed
    );
    assert_eq!(result.outputs.len(), 1);
    assert_eq!(result.outputs[0].content_type, "application/pdf");
    let written = result.save(&output).await.unwrap();
    assert_eq!(written, vec![output.clone()]);
    assert_eq!(tokio::fs::read(&output).await.unwrap(), b"%PDF-mini");
    assert!(!output
        .with_file_name(format!(
            "{}.wfpart",
            output.file_name().unwrap().to_string_lossy()
        ))
        .exists());

    let chunks: Vec<bytes::Bytes> = result.stream().await.unwrap().try_collect().await.unwrap();
    assert_eq!(chunks.concat(), b"%PDF-mini");
    let polls = requests_to(&server, "GET", "/v2/document-operations/WF-JOB-1")
        .await
        .len();
    assert_eq!(polls, 3, "two running reads, then completed");
    for path in [input, output] {
        let _ = tokio::fs::remove_file(path).await;
    }
}

#[tokio::test]
async fn a_failed_operation_is_an_operation_failed_error() {
    let server = MockServer::start().await;
    mount_tool_run(&server, "failed", 0).await;
    let error = client(&server)
        .tools()
        .compress_pdf(FileInput::bytes(&b"%PDF-1.7"[..], "form.pdf"), None)
        .await
        .unwrap_err();
    match &error {
        Error::OperationFailed(failure) => {
            assert_eq!(failure.code, "PDF_DANGEROUS_CONTENT");
            assert_eq!(failure.id, "WF-JOB-1");
            assert!(failure.operation.is_some());
        }
        other => panic!("expected OperationFailed, got {other:?}"),
    }
    assert_eq!(error.code(), Some("PDF_DANGEROUS_CONTENT"));
}

#[tokio::test]
async fn waiting_past_the_limit_is_a_wait_timeout_with_the_operation_id() {
    let server = MockServer::start().await;
    mount_tool_run(&server, "running", 0).await;
    let tools = client(&server)
        .tools()
        .with_options(RequestOptions::new().wait_timeout(Duration::from_millis(1200)));
    let error = tools
        .compress_pdf(FileInput::document("doc_in"), None)
        .await
        .unwrap_err();
    match error {
        Error::WaitTimeout { id, kind, .. } => {
            assert_eq!(id, "WF-JOB-1");
            assert_eq!(kind, "operation");
        }
        other => panic!("expected WaitTimeout, got {other:?}"),
    }
}

#[tokio::test]
async fn a_started_operation_can_be_waited_for_later() {
    let server = MockServer::start().await;
    mount_tool_run(&server, "completed", 1).await;
    let wf = client(&server);
    let operation = wf
        .tools()
        .start(ToolId::CompressPdf, FileInput::document("doc_in"), None)
        .await
        .unwrap();
    let result = wf.document_operations().wait(&operation.id).await.unwrap();
    assert_eq!(
        result.output().unwrap().version_id.as_deref(),
        Some("ver_out")
    );
    assert_eq!(result.bytes().await.unwrap().as_ref(), b"%PDF-mini");
}

#[tokio::test]
async fn multi_file_tools_send_further_inputs_in_order() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(
            ResponseTemplate::new(202)
                .set_body_json(json!({"operation": operation("queued"), "accepted": true})),
        )
        .mount(&server)
        .await;
    client(&server)
        .tools()
        .start(
            ToolId::MergePdf,
            vec![
                FileInput::document("doc_a"),
                FileInput::version("doc_b", "ver_b"),
                FileInput::document("doc_c"),
            ],
            None,
        )
        .await
        .unwrap();
    let body: Value = serde_json::from_slice(
        &requests_to(&server, "POST", "/v2/document-operations").await[0].body,
    )
    .unwrap();
    assert_eq!(body["documentId"], "doc_a");
    assert_eq!(
        body["inputs"],
        json!([{"documentId": "doc_b", "versionId": "ver_b"}, {"documentId": "doc_c"}])
    );
    let error = client(&server)
        .tools()
        .start(ToolId::MergePdf, FileInput::document("doc_a"), None)
        .await
        .unwrap_err();
    assert!(matches!(error, Error::InvalidInput(message) if message.contains("2 to 30")));
}

#[tokio::test]
async fn typed_parameters_serialize_with_wire_names() {
    let server = MockServer::start().await;
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(
            ResponseTemplate::new(202)
                .set_body_json(json!({"operation": operation("queued"), "accepted": true})),
        )
        .mount(&server)
        .await;
    let params = wellfriend::CompressPdfParams {
        profile: Some(wellfriend::CompressPdfProfile::AggressiveLossless),
        fast_web_view: Some(true),
        target_size: Some(2.0),
        ..Default::default()
    };
    client(&server)
        .tools()
        .start(
            ToolId::CompressPdf,
            FileInput::document("doc_in"),
            Some(params.into()),
        )
        .await
        .unwrap();
    let body: Value = serde_json::from_slice(
        &requests_to(&server, "POST", "/v2/document-operations").await[0].body,
    )
    .unwrap();
    assert_eq!(
        body["parameters"],
        json!({"profile": "aggressive_lossless", "fastWebView": true, "targetSize": 2})
    );
}

// ----------------------------------------------------------------------------------------------
// Pipelines
// ----------------------------------------------------------------------------------------------

fn step_operation(id: &str, tool: &str, state: &str) -> Value {
    let mut operation = operation(state);
    operation["id"] = json!(id);
    operation["toolId"] = json!(tool);
    operation
}

async fn mount_pipeline(server: &MockServer, last: Value, first: Option<Value>) {
    Mock::given(method("POST"))
        .and(path("/v2/document-operations"))
        .respond_with(|request: &Request| {
            let body: Value = serde_json::from_slice(&request.body).unwrap();
            let chained = body.get("source").is_some();
            let operation = if chained {
                step_operation("WF-JOB-2", "rotate-pdf", "waiting")
            } else {
                step_operation("WF-JOB-1", "compress-pdf", "queued")
            };
            ResponseTemplate::new(202)
                .set_body_json(json!({"operation": operation, "accepted": true}))
        })
        .mount(server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/document-operations/WF-JOB-2"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"operation": last})))
        .mount(server)
        .await;
    if let Some(first) = first {
        Mock::given(method("GET"))
            .and(path("/v2/document-operations/WF-JOB-1"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"operation": first})))
            .mount(server)
            .await;
    }
    Mock::given(method("GET"))
        .and(path("/v2/document-operations/WF-JOB-2/outputs"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"operationId": "WF-JOB-2", "outputs": [
            {"index": 0, "documentId": "doc_in", "versionId": "ver_out", "name": "in.pdf", "mimeType": "application/pdf", "sizeBytes": 9}
        ]})))
        .mount(server)
        .await;
}

#[tokio::test]
async fn a_pipeline_chains_operations_and_waits_only_for_the_last() {
    let server = MockServer::start().await;
    mount_pipeline(
        &server,
        step_operation("WF-JOB-2", "rotate-pdf", "completed"),
        None,
    )
    .await;
    let pipeline = client(&server)
        .pipeline([Step::compress_pdf(None), Step::rotate_pdf(None)])
        .with_options(RequestOptions::new().idempotency_key("run-key-0001"));
    let result = pipeline.run(FileInput::document("doc_in")).await.unwrap();
    assert_eq!(result.operation.id, "WF-JOB-2");
    assert_eq!(
        result.output().unwrap().version_id.as_deref(),
        Some("ver_out")
    );

    let posts = requests_to(&server, "POST", "/v2/document-operations").await;
    assert_eq!(posts.len(), 2, "every step is created at once");
    let first: Value = serde_json::from_slice(&posts[0].body).unwrap();
    let second: Value = serde_json::from_slice(&posts[1].body).unwrap();
    assert_eq!(first["documentId"], "doc_in");
    assert_eq!(first["toolId"], "compress-pdf");
    assert!(first.get("source").is_none());
    assert_eq!(second["source"], json!({"operationId": "WF-JOB-1"}));
    assert_eq!(second["toolId"], "rotate-pdf");
    assert!(second.get("documentId").is_none());
    assert_eq!(first["idempotencyKey"], "run-key-0001.step1");
    assert_eq!(second["idempotencyKey"], "run-key-0001.step2");
    assert_eq!(
        posts[1].headers.get("idempotency-key").unwrap(),
        "run-key-0001.step2"
    );
    assert!(
        requests_to(&server, "GET", "/v2/document-operations/WF-JOB-1")
            .await
            .is_empty(),
        "only the last step is polled"
    );
    let all = server.received_requests().await.unwrap();
    assert!(
        all.iter()
            .all(|request| !request.url.path().contains("workflow")),
        "no workflow is created"
    );
}

#[tokio::test]
async fn a_failed_pipeline_step_is_named() {
    let server = MockServer::start().await;
    let mut skipped = step_operation("WF-JOB-2", "rotate-pdf", "failed");
    skipped["errorCode"] = json!("SOURCE_FAILED");
    skipped["errorMessage"] = json!("The source operation failed.");
    mount_pipeline(
        &server,
        skipped,
        Some(step_operation("WF-JOB-1", "compress-pdf", "failed")),
    )
    .await;
    let error = client(&server)
        .pipeline([Step::compress_pdf(None), Step::rotate_pdf(None)])
        .run(FileInput::document("doc_in"))
        .await
        .unwrap_err();
    match error {
        Error::OperationFailed(failure) => {
            assert_eq!(failure.step, Some(1));
            assert_eq!(failure.code, "PDF_DANGEROUS_CONTENT");
            assert_eq!(failure.id, "WF-JOB-1");
            assert!(
                failure.message.starts_with("step 1 (compress-pdf): "),
                "{}",
                failure.message
            );
        }
        other => panic!("expected OperationFailed, got {other:?}"),
    }
}

// ----------------------------------------------------------------------------------------------
// Pagination
// ----------------------------------------------------------------------------------------------

#[tokio::test]
async fn lists_return_a_page_and_stream_every_page() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/v2/documents"))
        .and(query_param("cursor", "c2"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(
                json!({"items": [{"id": "doc_3", "title": "c"}], "nextCursor": null}),
            ),
        )
        .with_priority(1)
        .mount(&server)
        .await;
    Mock::given(method("GET"))
        .and(path("/v2/documents"))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"items": [{"id": "doc_1", "title": "a"}, {"id": "doc_2", "title": "b"}], "nextCursor": "c2"})))
        .with_priority(2)
        .mount(&server)
        .await;
    let wf = client(&server);
    let params = DocumentsListParams {
        limit: Some(2),
        q: Some("report".into()),
        ..Default::default()
    };
    let page = wf.documents().list(Some(params.clone())).await.unwrap();
    assert_eq!(page.items.len(), 2);
    assert!(page.has_more());
    let all: Vec<String> = wf
        .documents()
        .stream(Some(params))
        .map_ok(|document| document.id)
        .try_collect()
        .await
        .unwrap();
    assert_eq!(all, vec!["doc_1", "doc_2", "doc_3"]);
    let first = &requests_to(&server, "GET", "/v2/documents").await[0];
    assert_eq!(first.url.query(), Some("limit=2&q=report"));
}

// ----------------------------------------------------------------------------------------------
// Webhooks
// ----------------------------------------------------------------------------------------------

#[test]
fn webhook_signature_vectors() {
    let vectors: Value =
        serde_json::from_str(include_str!("fixtures/signature-vectors.json")).unwrap();
    let mut checked = 0;
    for vector in vectors["standardWebhooks"]["vectors"].as_array().unwrap() {
        let headers = vec![
            ("webhook-id", vector["id"].as_str().unwrap().to_owned()),
            (
                "webhook-timestamp",
                vector["timestamp"].as_str().unwrap().to_owned(),
            ),
            (
                "webhook-signature",
                vector["signature"].as_str().unwrap().to_owned(),
            ),
        ];
        let now = UNIX_EPOCH + Duration::from_secs(vector["now"].as_u64().unwrap());
        let outcome = WebhookVerifier::new([vector["secret"].as_str().unwrap()])
            .at(now)
            .verify(vector["body"].as_str().unwrap().as_bytes(), &headers);
        let name = vector["name"].as_str().unwrap();
        match vector["expect"].as_str().unwrap() {
            // A valid signature over a body that is not an event passes the signature check and
            // stops at parsing.
            "valid" => assert!(
                outcome.is_ok()
                    || outcome
                        .as_ref()
                        .unwrap_err()
                        .to_string()
                        .contains("not an event"),
                "{name}: {outcome:?}"
            ),
            "expired" => assert!(
                outcome.unwrap_err().to_string().contains("tolerance"),
                "{name}"
            ),
            _ => {
                let message = outcome.unwrap_err().to_string();
                assert!(
                    !message.contains("not an event"),
                    "{name} must fail the signature check: {message}"
                );
            }
        }
        checked += 1;
    }
    assert!(checked >= 3);
}

#[test]
fn a_verified_event_is_typed() {
    use base64::Engine;
    use hmac::{Hmac, Mac};
    let secret_bytes = [7u8; 32];
    let secret = format!(
        "whsec_{}",
        base64::engine::general_purpose::STANDARD.encode(secret_bytes)
    );
    let body = json!({
        "specversion": "1.0", "id": "evt_1", "source": "wellfriend://workspaces/ws_1", "type": "com.wellfriend.document-operation.completed.v2",
        "time": "2026-11-24T08:00:00.000Z", "datacontenttype": "application/json",
        "data": {"operationId": "WF-JOB-1", "tool": "compress-pdf", "state": "completed", "outputDocumentId": "doc_1"},
        "wellfriend": {"occurred_at": "2026-11-24T08:00:00.000Z", "resource_revision": null, "sequence": "4"}
    })
    .to_string();
    let timestamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
        .to_string();
    let mut mac = Hmac::<sha2::Sha256>::new_from_slice(&secret_bytes).unwrap();
    mac.update(format!("evt_1.{timestamp}.{body}").as_bytes());
    let signature = format!(
        "v1,{}",
        base64::engine::general_purpose::STANDARD.encode(mac.finalize().into_bytes())
    );
    let mut headers = reqwest::header::HeaderMap::new();
    headers.insert("webhook-id", "evt_1".parse().unwrap());
    headers.insert("webhook-timestamp", timestamp.parse().unwrap());
    headers.insert(
        "webhook-signature",
        format!("v1,bm90LXRoZS1zaWduYXR1cmU= {signature}")
            .parse()
            .unwrap(),
    );

    let event = wellfriend::verify_webhook(body.as_bytes(), &headers, &secret).unwrap();
    assert_eq!(
        event.event_type,
        "com.wellfriend.document-operation.completed.v2"
    );
    assert_eq!(event.wellfriend.sequence.as_deref(), Some("4"));
    match &event.data {
        WebhookEventData::DocumentOperationCompletedV2(data) => {
            assert_eq!(data.operation_id, "WF-JOB-1");
            assert_eq!(data.output_document_id.as_deref(), Some("doc_1"));
        }
        other => panic!("not typed: {other:?}"),
    }
    let tampered = body.replace("WF-JOB-1", "WF-JOB-2");
    assert!(matches!(
        wellfriend::verify_webhook(tampered.as_bytes(), &headers, &secret),
        Err(Error::WebhookVerification(_))
    ));
    let mut stale = headers.clone();
    stale.insert("webhook-timestamp", "1000".parse().unwrap());
    assert!(matches!(
        wellfriend::verify_webhook(body.as_bytes(), &stale, &secret),
        Err(Error::WebhookVerification(_))
    ));
}
