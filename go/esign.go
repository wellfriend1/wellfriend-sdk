package wellfriend

import (
	"context"
	"net/http"
)

// Validate checks the signatures of a signed PDF.
//
// POST /api/v2/esign/validate
func (s *EsignService) Validate(ctx context.Context, input FileInput, opts ...Option) (*EsignValidateResponse, error) {
	src, err := openSource(WithContentType(input, "application/pdf"))
	if err != nil {
		return nil, err
	}
	defer src.close()
	var out EsignValidateResponse
	err = s.c.do(ctx, &apiRequest{
		method: http.MethodPost, path: "/esign/validate",
		raw: &rawBody{open: src.open, size: src.size, contentType: src.contentType},
	}, &out, opts)
	if err != nil {
		return nil, err
	}
	return &out, nil
}

// Quote returns what a tool run or pipeline would cost, before running it.
// It is Pricing.Quote.
func (c *Client) Quote(ctx context.Context, params *PricingQuoteParams, opts ...Option) (*Quote, error) {
	return c.Pricing.Quote(ctx, params, opts...)
}
