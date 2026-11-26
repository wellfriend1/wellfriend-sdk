// A complete journey with the TypeScript SDK: process a PDF, read the new version, share it with a
// secure link, and receive webhooks about it. Run with a test key:
//
//   WELLFRIEND_API_KEY=wf_v2_test_... npx tsx examples/document-journey.ts input.pdf
import { Wellfriend, WellfriendError } from "wellfriend-document-sdk";

async function main(): Promise<void> {
  const input = process.argv[2] ?? "input.pdf";
  const wf = new Wellfriend(); // reads WELLFRIEND_API_KEY

  // Process: compress the file and save the result.
  const result = await wf.tools.compressPdf(input, { profile: "medium" });
  await result.save("compressed.pdf");
  const output = result.outputs[0]!;
  console.log(`Compressed into version ${output.versionId} of ${output.documentId}`);

  // Version: the document now holds the new immutable version.
  const { document } = await wf.documents.get(output.documentId!);
  console.log(`Current version: ${document.currentVersion?.id} (${document.currentVersion?.sizeBytes} bytes)`);

  // Link: share that version.
  const link = await wf.secureLinks.create({ documentId: output.documentId!, versionId: output.versionId!, authenticationMode: "PUBLIC_UNLISTED" });
  console.log("Secure link:", link);

  // Webhook: subscribe an endpoint and send it a test event.
  const endpoint = (await wf.webhooks.endpoints.create({
    url: "https://example.com/wellfriend/webhooks",
    description: "Journey receiver",
    eventFilters: ["com.wellfriend.document.version.created.v2", "com.wellfriend.webhook.test.v2"],
  })) as { endpoint?: { id?: string }; signingSecret?: string };
  if (endpoint.endpoint?.id) await wf.webhooks.endpoints.test(endpoint.endpoint.id);
  // Your receiver checks each delivery with wf.webhooks.verify(rawBody, request.headers, signingSecret).
}

main().catch((error: unknown) => {
  console.error(error instanceof WellfriendError ? error.message : error);
  process.exitCode = 1;
});
