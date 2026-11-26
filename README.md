# Wellfriend SDKs

Official SDKs for the [Wellfriend](https://wellfriend.dev) document API (v2). Each one talks to
`https://wellfriend.dev/api/v2` by default and needs only an API key.

| Language | Install | Folder |
| --- | --- | --- |
| TypeScript / JavaScript (Node.js 20+) | `npm install wellfriend-document-sdk` | [typescript/](typescript/) |
| Python 3.10+ | `pip install -U wellfriend-document-sdk` | [python/](python/) |
| Rust 1.80+ | `cargo add wellfriend-document-sdk` | [rust/](rust/) |
| Go 1.25+ | `go get wellfriend.dev/go/wellfriend@latest` | [go/](go/) |

The npm package also installs the `wellfriend` command line tool:
`npm install -g wellfriend-document-sdk`, then run `wellfriend --help`.

## Quickstart

```python
from wellfriend import Wellfriend

Wellfriend().tools.compress_pdf("in.pdf").save("out.pdf")
```

Every SDK has the same shape: one client, one method per tool that uploads, runs, waits and returns the result,
typed resources for the rest of the API, and one webhook verifier. Each folder's README has its own quickstart.

## Get an API key

Sign in at [wellfriend.dev](https://wellfriend.dev), open **Developer API → API keys**
(`https://wellfriend.dev/dashboard/developer-api/keys`) and create a key. Test keys start with `wf_v2_test`,
live keys with `wf_v2_live`. Set it as `WELLFRIEND_API_KEY`.

## Documentation

- [SDKs and CLI](https://wellfriend.dev/docs/sdk-cli)
- [Webhook signatures](https://wellfriend.dev/docs/webhooks/signatures)

## About this repository

The SDKs are developed in Wellfriend's main repository and exported here on each release. Please report issues
here; pull requests are reviewed and applied upstream.

## License

MIT
