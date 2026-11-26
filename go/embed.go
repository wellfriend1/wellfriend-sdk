package wellfriend

import "context"

// ToolEmbedSessionParams are the fields of a TOOL embed session: one tool
// workspace in your page, charged like the API.
type ToolEmbedSessionParams struct {
	// ToolID is the tool the page shows, for example ToolCompressPDF.
	ToolID ToolID `json:"toolId"`
	// ParentOrigin is the origin of the page that embeds the tool.
	ParentOrigin string `json:"parentOrigin"`
	// Preset holds the option values the workspace opens with.
	Preset map[string]any `json:"preset,omitempty"`
	// LockedParameters are the options the user cannot change.
	LockedParameters []string `json:"lockedParameters,omitempty"`
	// Source is a stored document the workspace opens with.
	Source *ToolEmbedSource `json:"source,omitempty"`
	// Branding holds your own labels and colours.
	Branding map[string]string `json:"branding,omitempty"`
	// HostReference is your own reference, returned with the session.
	HostReference *string `json:"hostReference,omitempty"`
	// TTLSeconds is how long the session lives.
	TTLSeconds *int64 `json:"ttlSeconds,omitempty"`
}

// ToolEmbedSource is a stored document a TOOL embed session opens with.
type ToolEmbedSource struct {
	DocumentID string  `json:"documentId"`
	VersionID  *string `json:"versionId,omitempty"`
}

type toolEmbedSessionBody struct {
	Surface string `json:"surface"`
	*ToolEmbedSessionParams
}

// CreateTool creates a TOOL embed session (POST /api/v2/embed-sessions with
// surface TOOL). Send its token and frame URL to your page.
func (s *EmbedSessionsService) CreateTool(ctx context.Context, params *ToolEmbedSessionParams, opts ...Option) (*Object, error) {
	if params == nil {
		params = &ToolEmbedSessionParams{}
	}
	var out Object
	body := toolEmbedSessionBody{Surface: "TOOL", ToolEmbedSessionParams: params}
	if err := s.c.do(ctx, &apiRequest{method: "POST", path: "/embed-sessions", body: body, hasBody: true}, &out, opts); err != nil {
		return nil, err
	}
	return &out, nil
}
