"""The Wellfriend document API for Python.

>>> from wellfriend import Wellfriend
>>> wf = Wellfriend()
>>> wf.tools.compress_pdf("in.pdf").save("out.pdf")
"""

from ._base_client import RequestOptions
from ._client import AsyncWellfriend, Wellfriend
from ._core_models import Document, DocumentVersion, Output, Usage
from ._exceptions import (
    APIError,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    ConnectionError,
    NotFoundError,
    OperationFailedError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
    TimeoutError,
    ValidationError,
    WaitTimeoutError,
    WebhookVerificationError,
    WellfriendError,
)
from ._files import DocumentRef, File, FileInput
from ._generated.models import Quote, Upload
from ._models import ApiObject, Model
from ._operations import (
    AsyncOperation,
    AsyncToolResult,
    AsyncWorkflowRun,
    Operation,
    ToolResult,
    WorkflowRun,
    WorkflowRunStep,
)
from ._pagination import AsyncPage, AsyncPaginator, SyncPage
from ._pipelines import AsyncDefinedWorkflow, AsyncPipeline, DefinedWorkflow, Pipeline, Step
from ._transfers import AsyncBinaryContent, BinaryContent
from ._version import __version__
from .webhooks import WebhookEvent, verify_webhook

__all__ = [
    "__version__",
    "Wellfriend",
    "AsyncWellfriend",
    "RequestOptions",
    "FileInput",
    "File",
    "DocumentRef",
    "Document",
    "DocumentVersion",
    "Output",
    "Usage",
    "Operation",
    "AsyncOperation",
    "ToolResult",
    "AsyncToolResult",
    "WorkflowRun",
    "AsyncWorkflowRun",
    "WorkflowRunStep",
    "Pipeline",
    "AsyncPipeline",
    "DefinedWorkflow",
    "AsyncDefinedWorkflow",
    "Step",
    "Quote",
    "Upload",
    "SyncPage",
    "AsyncPage",
    "AsyncPaginator",
    "BinaryContent",
    "AsyncBinaryContent",
    "ApiObject",
    "Model",
    "WebhookEvent",
    "verify_webhook",
    "WellfriendError",
    "APIError",
    "BadRequestError",
    "ValidationError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "RateLimitError",
    "ServerError",
    "ConnectionError",
    "TimeoutError",
    "OperationFailedError",
    "WaitTimeoutError",
    "WebhookVerificationError",
]
