package wellfriend

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// ToolsService runs tools. Every tool in the catalog has a typed method,
// such as CompressPDF; Run takes any tool id.
type ToolsService struct{ c *Client }

// ToolParams are the options of one tool. Every generated XxxParams type
// is one, and so is Step, for any tool by id. Pipelines take
// a list of them as their steps.
type ToolParams interface {
	ToolID() ToolID
}

// Params are tool options as a free-form map, for Run and Step.
type Params map[string]any

// Step is a pipeline step (or Run's options) for any tool, by id. Params may
// be nil, a Params map, or the tool's typed XxxParams. The typed XxxParams
// are steps too, and the compiler checks them:
//
//	wf.Pipeline(&wellfriend.CompressPDFParams{}, wellfriend.Step{Tool: "rotate-pdf", Params: wellfriend.Params{"angle": "90"}})
type Step struct {
	Tool   ToolID
	Params any
}

// ToolID returns the step's tool.
func (s Step) ToolID() ToolID { return s.Tool }

// MarshalJSON encodes the step's options.
func (s Step) MarshalJSON() ([]byte, error) {
	if s.Params == nil {
		return []byte("{}"), nil
	}
	data, err := json.Marshal(s.Params)
	if err != nil || string(data) == "null" {
		return []byte("{}"), err
	}
	return data, nil
}

func (s Step) toolAssets() []toolAsset {
	if carrier, ok := s.Params.(assetCarrier); ok {
		return carrier.toolAssets()
	}
	return nil
}

// toolAsset is a named file a tool reads besides its input, such as a
// watermark image.
type toolAsset struct {
	name   string
	input  FileInput
	inline bool
}

type assetCarrier interface {
	toolAssets() []toolAsset
}

// Usage is what a run cost, when the API reports it.
type Usage struct {
	RequestUnits *int64 `json:"requestUnits,omitempty"`
	Credits      *int64 `json:"credits,omitempty"`
}

// ToolResult is a finished (or, with WithoutWait, started) tool run or
// pipeline.
type ToolResult struct {
	// Operation is the operation that produced the outputs: the tool's own,
	// or a pipeline's last step.
	Operation *Operation
	// Outputs lists the stored outputs. The first is the whole result; a
	// result of several files (a split, page images) is a ZIP whose parts
	// follow it.
	Outputs []OperationOutput
	// Usage is what the run cost, when the API reports it.
	Usage *Usage
	// Steps are the operations of a pipeline, in order; nil for a single tool.
	Steps []*Operation
	// Run is the workflow run, for a result of WorkflowRuns.Wait.
	Run *WorkflowRun

	c    *Client
	opts []Option
}

// Done reports whether the run has finished.
func (r *ToolResult) Done() bool {
	if r.Run != nil {
		return r.Run.State.Terminal()
	}
	return r.Operation != nil && r.Operation.State.Terminal()
}

// Wait finishes a run started with WithoutWait, filling in Outputs.
func (r *ToolResult) Wait(ctx context.Context, opts ...Option) error {
	if r.Done() && (len(r.Outputs) > 0 || r.Operation == nil) {
		return nil
	}
	all := append(append([]Option(nil), r.opts...), opts...)
	var (
		done *ToolResult
		err  error
	)
	if r.Run != nil {
		done, err = r.c.WorkflowRuns.Wait(ctx, r.Run.ID, all...)
	} else {
		done, err = r.c.DocumentOperations.Wait(ctx, r.Operation.ID, all...)
	}
	if err != nil {
		return err
	}
	*r = *done
	return nil
}

// Output returns the first output, or nil when there is none.
func (r *ToolResult) Output() *OperationOutput {
	if len(r.Outputs) == 0 {
		return nil
	}
	return &r.Outputs[0]
}

// Stream opens the first output for reading. Close it when done.
func (r *ToolResult) Stream(ctx context.Context, opts ...Option) (*Download, error) {
	out := r.Output()
	if out == nil {
		return nil, errors.New("wellfriend: the result has no stored output")
	}
	return r.c.downloadOutput(ctx, out, append(append([]Option(nil), r.opts...), opts...))
}

// Bytes reads the first output into memory.
func (r *ToolResult) Bytes(ctx context.Context, opts ...Option) ([]byte, error) {
	d, err := r.Stream(ctx, opts...)
	if err != nil {
		return nil, err
	}
	return d.Bytes()
}

// Save streams the first output to path. When path is an existing directory
// and the result has several files, each part is written into it under its
// own name; otherwise the whole result is written into it under its name.
func (r *ToolResult) Save(ctx context.Context, path string, opts ...Option) error {
	all := append(append([]Option(nil), r.opts...), opts...)
	if info, err := os.Stat(path); err == nil && info.IsDir() {
		parts := r.Outputs
		if len(parts) > 1 {
			parts = parts[1:]
			ready := true
			for _, p := range parts {
				if p.DocumentID == nil || p.VersionID == nil {
					ready = false
				}
			}
			if ready {
				for i := range parts {
					d, err := r.c.downloadOutput(ctx, &parts[i], all)
					if err != nil {
						return err
					}
					if err := d.Save(filepath.Join(path, safeName(parts[i].Name, d.Filename))); err != nil {
						return err
					}
				}
				return nil
			}
		}
		out := r.Output()
		if out == nil {
			return errors.New("wellfriend: the result has no stored output")
		}
		d, err := r.c.downloadOutput(ctx, out, all)
		if err != nil {
			return err
		}
		return d.Save(filepath.Join(path, safeName(out.Name, d.Filename)))
	}
	d, err := r.Stream(ctx, opts...)
	if err != nil {
		return err
	}
	return d.Save(path)
}

func safeName(names ...string) string {
	for _, n := range names {
		if b := filepath.Base(n); n != "" && b != "." && b != "/" && b != `\` {
			return b
		}
	}
	return "output"
}

func (c *Client) downloadOutput(ctx context.Context, out *OperationOutput, opts []Option) (*Download, error) {
	if out.DocumentID == nil || out.VersionID == nil {
		return nil, fmt.Errorf("wellfriend: output %q is part of a ZIP result and is not stored on its own; download the first output", out.Name)
	}
	return c.DocumentVersions.Download(ctx, *out.DocumentID, *out.VersionID, opts...)
}

// Run runs any tool by id. params may be nil, a Params map, or the tool's
// typed XxxParams. input may be a Files group for tools that read several
// files.
func (s *ToolsService) Run(ctx context.Context, tool ToolID, input FileInput, params any, opts ...Option) (*ToolResult, error) {
	var tp ToolParams
	switch p := params.(type) {
	case nil:
	case ToolParams:
		if p.ToolID() != tool {
			return nil, fmt.Errorf("wellfriend: %T are options of %s, not %s", p, p.ToolID(), tool)
		}
		tp = p
	case Params:
		tp = Step{Tool: tool, Params: p}
	case map[string]any:
		tp = Step{Tool: tool, Params: p}
	default:
		data, err := json.Marshal(p)
		if err != nil {
			return nil, fmt.Errorf("wellfriend: encoding %s options: %w", tool, err)
		}
		var m Params
		if err := json.Unmarshal(data, &m); err != nil {
			return nil, fmt.Errorf("wellfriend: %s options must encode as a JSON object", tool)
		}
		tp = Step{Tool: tool, Params: m}
	}
	return s.run(ctx, tool, []FileInput{input}, tp, opts)
}

type docRef struct {
	DocumentID string `json:"documentId"`
	VersionID  string `json:"versionId,omitempty"`
}

type assetRef struct {
	DocumentID string `json:"documentId,omitempty"`
	VersionID  string `json:"versionId,omitempty"`
	Content    string `json:"content,omitempty"`
	FileName   string `json:"fileName,omitempty"`
}

type operationRequest struct {
	DocumentID string              `json:"documentId"`
	VersionID  string              `json:"versionId,omitempty"`
	ToolID     ToolID              `json:"toolId"`
	Parameters any                 `json:"parameters,omitempty"`
	Inputs     []docRef            `json:"inputs,omitempty"`
	Assets     map[string]assetRef `json:"assets,omitempty"`
}

func (s *ToolsService) run(ctx context.Context, tool ToolID, inputs []FileInput, params ToolParams, opts []Option) (*ToolResult, error) {
	inputs = flatten(inputs)
	if limits, ok := toolInputLimits[tool]; ok {
		if len(inputs) < limits[0] || len(inputs) > limits[1] {
			if limits[0] == limits[1] {
				return nil, fmt.Errorf("wellfriend: %s takes %d input file(s), got %d", tool, limits[0], len(inputs))
			}
			return nil, fmt.Errorf("wellfriend: %s takes %d to %d input files, got %d", tool, limits[0], limits[1], len(inputs))
		}
	} else if len(inputs) == 0 {
		return nil, errors.New("wellfriend: an input file is required")
	}
	inner := withoutKey(opts)
	refs, err := s.c.resolveInputs(ctx, inputs, inner)
	if err != nil {
		return nil, err
	}
	body := &operationRequest{DocumentID: refs[0].DocumentID, VersionID: refs[0].VersionID, ToolID: tool, Inputs: refs[1:]}
	if params != nil {
		body.Parameters = params
		if carrier, ok := params.(assetCarrier); ok {
			if body.Assets, err = s.c.resolveAssets(ctx, carrier.toolAssets(), inner); err != nil {
				return nil, err
			}
		}
	}
	var created struct {
		Operation Operation `json:"operation"`
		Accepted  bool      `json:"accepted"`
	}
	err = s.c.do(ctx, &apiRequest{
		method: http.MethodPost, path: "/document-operations", body: body, idempotent: true, keyInBody: true,
	}, &created, opts)
	if err != nil {
		return nil, err
	}
	if s.c.settingsFor(opts).noWait {
		return &ToolResult{Operation: &created.Operation, c: s.c, opts: inner}, nil
	}
	return s.c.DocumentOperations.Wait(ctx, created.Operation.ID, inner...)
}

// resolveInputs uploads local inputs (a few at a time) and returns the
// stored versions in order.
func (c *Client) resolveInputs(ctx context.Context, inputs []FileInput, opts []Option) ([]docRef, error) {
	refs := make([]docRef, len(inputs))
	errs := make([]error, len(inputs))
	var wg sync.WaitGroup
	slots := make(chan struct{}, 4)
	for i, in := range inputs {
		switch v := in.(type) {
		case *documentRef:
			if v.documentID == "" {
				errs[i] = errors.New("wellfriend: ExistingDocument needs a document id")
			}
			refs[i] = docRef{DocumentID: v.documentID, VersionID: v.versionID}
			continue
		case *Document:
			refs[i] = docRef{DocumentID: v.ID}
			if v.CurrentVersion != nil {
				refs[i].VersionID = v.CurrentVersion.ID
			}
			continue
		}
		wg.Add(1)
		go func(i int, in FileInput) {
			defer wg.Done()
			slots <- struct{}{}
			defer func() { <-slots }()
			doc, err := c.Documents.Upload(ctx, in, nil, opts...)
			if err != nil {
				errs[i] = err
				return
			}
			refs[i] = docRef{DocumentID: doc.ID}
			if doc.CurrentVersion != nil {
				refs[i].VersionID = doc.CurrentVersion.ID
			}
		}(i, in)
	}
	wg.Wait()
	if err := errors.Join(errs...); err != nil {
		return nil, err
	}
	return refs, nil
}

const maxInlineAsset = 2 << 20

func (c *Client) resolveAssets(ctx context.Context, assets []toolAsset, opts []Option) (map[string]assetRef, error) {
	out := map[string]assetRef{}
	for _, a := range assets {
		if a.input == nil {
			continue
		}
		if !a.inline {
			refs, err := c.resolveInputs(ctx, []FileInput{a.input}, opts)
			if err != nil {
				return nil, err
			}
			out[a.name] = assetRef{DocumentID: refs[0].DocumentID, VersionID: refs[0].VersionID}
			continue
		}
		src, err := openSource(a.input)
		if err != nil {
			return nil, err
		}
		if src.size > maxInlineAsset {
			src.close()
			return nil, fmt.Errorf("wellfriend: %s is larger than %d bytes", a.name, maxInlineAsset)
		}
		rc, err := src.open()
		if err != nil {
			src.close()
			return nil, err
		}
		data, err := io.ReadAll(rc)
		rc.Close()
		src.close()
		if err != nil {
			return nil, err
		}
		out[a.name] = assetRef{Content: base64.StdEncoding.EncodeToString(data), FileName: src.name}
	}
	if len(out) == 0 {
		return nil, nil
	}
	return out, nil
}

// Terminal reports whether the operation has finished.
func (s OperationState) Terminal() bool {
	return s == OperationStateCompleted || s == OperationStateFailed || s == OperationStateCancelled
}

// Terminal reports whether the run has finished.
func (s WorkflowRunState) Terminal() bool {
	return s == WorkflowRunStateSucceeded || s == WorkflowRunStateFailed || s == WorkflowRunStateCancelled
}

// Wait waits for an operation to finish and returns its result. It polls
// with backoff (0.5 s growing to 5 s) for up to the wait timeout (default
// 15 min, see WithWaitTimeout). A failed or cancelled operation returns an
// *OperationFailedError; running out of time returns a *WaitTimeoutError.
func (s *DocumentOperationsService) Wait(ctx context.Context, operationID string, opts ...Option) (*ToolResult, error) {
	set := s.c.settingsFor(opts)
	deadline := time.Now().Add(set.waitTimeout)
	delay := 500 * time.Millisecond
	for {
		op, err := s.Get(ctx, operationID, opts...)
		if err != nil {
			return nil, err
		}
		switch {
		case op.State == OperationStateCompleted:
			return s.c.operationResult(ctx, op, opts)
		case op.State.Terminal():
			return nil, operationFailure(op)
		}
		if !time.Now().Add(delay).Before(deadline) {
			return nil, &WaitTimeoutError{OperationID: operationID, Waited: set.waitTimeout}
		}
		if err := sleepCtx(ctx, delay); err != nil {
			return nil, err
		}
		delay = min(delay*3/2, 5*time.Second)
	}
}

func operationFailure(op *Operation) error {
	e := &OperationFailedError{State: string(op.State), Operation: op}
	if op.ErrorCode != nil {
		e.Code = *op.ErrorCode
	}
	if op.ErrorMessage != nil {
		e.Message = *op.ErrorMessage
	}
	return e
}

// operationResult loads a completed operation's outputs.
func (c *Client) operationResult(ctx context.Context, op *Operation, opts []Option) (*ToolResult, error) {
	res := &ToolResult{Operation: op, c: c, opts: opts, Usage: usageOf(op.Result)}
	outs, err := c.DocumentOperations.Outputs(ctx, op.ID, opts...)
	switch {
	case err == nil:
		res.Outputs = outs.Outputs
	case IsNotFound(err) || IsConflict(err):
		if op.OutputDocumentID != nil && op.OutputVersionID != nil {
			res.Outputs = []OperationOutput{{DocumentID: op.OutputDocumentID, VersionID: op.OutputVersionID}}
		}
	default:
		return nil, err
	}
	return res, nil
}

func usageOf(result json.RawMessage) *Usage {
	if len(result) == 0 {
		return nil
	}
	var u Usage
	if json.Unmarshal(result, &u) != nil || (u.Credits == nil && u.RequestUnits == nil) {
		return nil
	}
	return &u
}
