"""A full journey: upload, process, read versions, share a link and receive webhooks.

    WELLFRIEND_API_KEY=wf_v2_test_... python journey.py report.pdf https://example.com/hooks
"""

from __future__ import annotations

import sys

from wellfriend import Wellfriend


def main(path: str, webhook_url: str) -> None:
    wf = Wellfriend()  # reads WELLFRIEND_API_KEY

    # Process: upload the file and compress it in one call.
    result = wf.tools.compress_pdf(path, profile="medium")
    result.save("compressed.pdf")
    print("compressed:", result.outputs[0].size_bytes, "bytes")

    # Every result is a new immutable version of the document.
    for version in wf.document_versions.list(result.document_id):
        print("version", version.version_number, version.operation, version.size_bytes)

    # Share the processed version with a secure link.
    link = wf.secure_links.create(
        document_id=result.document_id,
        version_id=result.version_id,
        authentication_mode="PUBLIC_UNLISTED",
    )
    print("link:", link.to_dict())

    # Receive webhooks for new versions, and send a test delivery.
    endpoint = wf.webhooks.endpoints.create(
        url=webhook_url,
        event_filters=["com.wellfriend.document.version.created.v2", "com.wellfriend.webhook.test.v2"],
    )
    endpoint_id = endpoint.to_dict().get("endpoint", endpoint.to_dict()).get("id")
    wf.webhooks.endpoints.test(endpoint_id)
    print("webhook endpoint:", endpoint_id)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
