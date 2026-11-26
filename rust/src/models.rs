//! Typed models of the core resources whose shapes the API document leaves open.
//!
//! Every model keeps fields it does not know in `extra`, so nothing the API sends is lost.

use serde::{Deserialize, Serialize};

use crate::generated::models::Upload;
use crate::Object;

string_enum! {
    /// The state of a document operation.
    OperationState {
        Waiting => "waiting",
        Queued => "queued",
        Running => "running",
        Completed => "completed",
        Failed => "failed",
        Cancelled => "cancelled",
    }
}

impl OperationState {
    /// Whether the operation has finished: completed, failed, or
    /// cancelled (state `cancelled`, also accepted as `canceled`).
    pub fn is_terminal(&self) -> bool {
        matches!(
            self,
            OperationState::Completed | OperationState::Failed | OperationState::Cancelled
        ) || matches!(self, OperationState::Unknown(value) if value == "canceled" || value == "dead_letter")
    }
}

string_enum! {
    /// Where an operation's output went.
    OutputKind {
        /// A new version of the input document.
        Version => "version",
        /// A new, derived document.
        Artifact => "artifact",
    }
}

/// A document stored in the workspace.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Document {
    /// The document id (`doc_...`).
    pub id: String,
    /// The title, by default the uploaded file name.
    #[serde(default)]
    pub title: String,
    /// The classification, for example `private`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub classification: Option<String>,
    /// The lifecycle state, for example `READY`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lifecycle_state: Option<String>,
    /// `live` or `test`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub environment: Option<String>,
    /// The current immutable version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current_version: Option<DocumentVersion>,
    /// When the document was created (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    /// When the document last changed (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

impl Document {
    /// The id of the current version, when the document has one.
    pub fn current_version_id(&self) -> Option<&str> {
        self.current_version
            .as_ref()
            .map(|version| version.id.as_str())
    }
}

/// One immutable version of a document.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DocumentVersion {
    /// The version id (`ver_...`).
    pub id: String,
    /// 1 for the upload, then one more for each new version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version_number: Option<i64>,
    /// What created the version, for example `ingest` or a tool id.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub operation: Option<String>,
    /// The content type, for example `application/pdf`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mime_type: Option<String>,
    /// The size in bytes.
    #[serde(
        default,
        deserialize_with = "crate::util::u64_lenient",
        skip_serializing_if = "Option::is_none"
    )]
    pub size_bytes: Option<u64>,
    /// The SHA-256 of the content, in hex.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sha256: Option<String>,
    /// The validation state, for example `VALID`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub validation_state: Option<String>,
    /// When the version was created (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

/// A document operation: one tool run on one or more document versions.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Operation {
    /// The operation id.
    pub id: String,
    /// The tool that runs.
    #[serde(default)]
    pub tool_id: crate::ToolId,
    /// The current state.
    #[serde(default)]
    pub state: OperationState,
    /// The input document (absent while the operation waits on another one).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub document_id: Option<String>,
    /// The input version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input_version_id: Option<String>,
    /// The document holding the output, once completed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output_document_id: Option<String>,
    /// The output version, once completed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output_version_id: Option<String>,
    /// Whether the output is a new version of the input or a new document.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub output_kind: Option<OutputKind>,
    /// The tool parameters as stored (secrets are never returned).
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub parameters: Object,
    /// The tool's result details, for example compression statistics.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub result: Object,
    /// Why the operation failed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_code: Option<String>,
    /// A readable explanation of the failure.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error_message: Option<String>,
    /// When the operation was accepted (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    /// When processing started.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    /// When the operation finished.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_at: Option<String>,
    /// True when an identical earlier result was returned without processing again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reused: Option<bool>,
    /// True when a damaged input PDF was repaired before the tool ran.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub input_repaired: Option<bool>,
    /// Further inputs, for tools that read several files.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub inputs: Option<Vec<VersionRef>>,
    /// The earlier operation whose output this one reads.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<Object>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

impl Operation {
    /// The output file name the tool reported, when it reported one.
    pub fn output_file_name(&self) -> Option<&str> {
        self.result.get("fileName").and_then(|value| value.as_str())
    }
}

/// A document version reference.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct VersionRef {
    /// The document id.
    pub document_id: String,
    /// The version id; omitted means the current version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version_id: Option<String>,
}

/// One output file of an operation.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Output {
    /// 0 for the whole output; 1 and up for the files inside a ZIP output.
    #[serde(default)]
    pub index: u32,
    /// The document holding this output (for a part inside a ZIP, once it has been read).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub document_id: Option<String>,
    /// The version holding this output.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub version_id: Option<String>,
    /// The file name.
    #[serde(default, rename = "name")]
    pub filename: String,
    /// The content type.
    #[serde(default, rename = "mimeType")]
    pub content_type: String,
    /// The size in bytes.
    #[serde(
        default,
        deserialize_with = "crate::util::u64_lenient",
        skip_serializing_if = "Option::is_none"
    )]
    pub size_bytes: Option<u64>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

/// The outputs of an operation.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct OperationOutputs {
    /// The operation id.
    #[serde(default)]
    pub operation_id: String,
    /// Index 0 is the whole output; a ZIP output lists its files from index 1.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub outputs: Vec<Output>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

string_enum! {
    /// The status of a workflow definition.
    WorkflowStatus {
        Draft => "DRAFT",
        Published => "PUBLISHED",
        Archived => "ARCHIVED",
    }
}

/// A workflow definition.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Workflow {
    /// The workflow id (`wf_...`).
    pub id: String,
    /// The name.
    #[serde(default)]
    pub name: String,
    /// The description.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    /// `DRAFT` until published.
    #[serde(default)]
    pub status: WorkflowStatus,
    /// `live` or `test`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub environment: Option<String>,
    /// The trigger definition.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trigger: Option<serde_json::Value>,
    /// The workflow graph (`wellfriend-workflow/v2`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub graph: Option<serde_json::Value>,
    /// The draft's version number.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub current_version: Option<i64>,
    /// When the workflow was created (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    /// When the workflow last changed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub updated_at: Option<String>,
    /// When it was last published.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub published_at: Option<String>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

string_enum! {
    /// The state of a workflow run or step.
    RunState {
        Pending => "PENDING",
        Running => "RUNNING",
        Waiting => "WAITING",
        Succeeded => "SUCCEEDED",
        Failed => "FAILED",
        Cancelled => "CANCELLED",
        Skipped => "SKIPPED",
    }
}

impl RunState {
    /// Whether the run has finished, successfully or not.
    pub fn is_terminal(&self) -> bool {
        matches!(
            self,
            RunState::Succeeded | RunState::Failed | RunState::Cancelled
        )
    }
}

/// One run of a workflow.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkflowRun {
    /// The run id (`wfrun_...`).
    pub id: String,
    /// The workflow.
    #[serde(default)]
    pub workflow_id: String,
    /// The published version that runs.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub workflow_version_id: Option<String>,
    /// The current state.
    #[serde(default)]
    pub state: RunState,
    /// The run input.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub input: Object,
    /// The run output.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub output: Object,
    /// The failure, when the run failed (`{"code": ...}`).
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub error: Object,
    /// The idempotency key the run was started with.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub idempotency_key: Option<String>,
    /// The steps, one per graph node.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub steps: Vec<WorkflowStep>,
    /// When the run was created (RFC 3339).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub created_at: Option<String>,
    /// When it started.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    /// When it finished.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_at: Option<String>,
    /// When it was cancelled.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cancelled_at: Option<String>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

impl WorkflowRun {
    /// The failure code, when the run failed.
    pub fn error_code(&self) -> Option<&str> {
        self.error.get("code").and_then(|value| value.as_str())
    }

    /// The step for a graph node.
    pub fn step(&self, node_id: &str) -> Option<&WorkflowStep> {
        self.steps.iter().find(|step| step.node_id == node_id)
    }
}

/// One step of a workflow run.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct WorkflowStep {
    /// The step id.
    pub id: String,
    /// The graph node this step runs.
    #[serde(default)]
    pub node_id: String,
    /// `action`, `completion`, `wait`, `branch` and so on.
    #[serde(default)]
    pub node_type: String,
    /// The action of an action node, for example `document-operations.create`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub action: Option<String>,
    /// The step state.
    #[serde(default)]
    pub state: RunState,
    /// The approval to decide, for an approval step.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub approval_id: Option<String>,
    /// The attempt number.
    #[serde(default)]
    pub attempt: i64,
    /// The step input.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub input: Object,
    /// The step output; for a tool step, the operation.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub output: Object,
    /// The failure, when the step failed.
    #[serde(default, deserialize_with = "crate::util::null_default")]
    pub error: Object,
    /// When the step started.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub started_at: Option<String>,
    /// When the step finished.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub completed_at: Option<String>,
    /// Fields this SDK version does not model.
    #[serde(flatten)]
    pub extra: Object,
}

/// The answer to completing a resumable upload.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum UploadCompletion {
    /// The document was created (or already existed for this upload).
    Document {
        /// The new document.
        document: Document,
        /// False when the upload had already been completed.
        #[serde(default)]
        created: bool,
    },
    /// The parts are still being assembled: poll the upload until it is `completed`.
    Pending(Upload),
}
