package wellfriend

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// MaxPipelineSteps is the most steps one pipeline may have.
const MaxPipelineSteps = 10

// Pipeline runs several tools on one file, each step reading the previous
// step's output with no download or upload in between.
type Pipeline struct {
	c     *Client
	steps []ToolParams
	err   error
}

// Pipeline returns a pipeline of the given steps, in order. Each step is a
// tool's typed options, such as &CompressPDFParams{}, or a Step.
//
//	res, err := wf.Pipeline(&wellfriend.CompressPDFParams{}, &wellfriend.OCRPDFParams{}).
//		Run(ctx, wellfriend.File("scan.pdf"))
func (c *Client) Pipeline(steps ...ToolParams) *Pipeline {
	return &Pipeline{c: c, steps: steps, err: checkSteps(steps)}
}

func checkSteps(steps []ToolParams) error {
	if len(steps) == 0 {
		return errors.New("wellfriend: a pipeline needs at least one step")
	}
	if len(steps) > MaxPipelineSteps {
		return fmt.Errorf("wellfriend: a pipeline has at most %d steps, got %d", MaxPipelineSteps, len(steps))
	}
	for i, st := range steps {
		if st == nil {
			return fmt.Errorf("wellfriend: pipeline step %d is nil", i+1)
		}
		if limits, ok := toolInputLimits[st.ToolID()]; ok && limits[0] > 1 {
			return fmt.Errorf("wellfriend: %s reads several files and cannot be a pipeline step", st.ToolID())
		}
		if _, err := json.Marshal(st); err != nil {
			return fmt.Errorf("wellfriend: pipeline step %d: %w", i+1, err)
		}
	}
	return nil
}

type operationSource struct {
	OperationID string `json:"operationId"`
}

type chainedOperationRequest struct {
	DocumentID string              `json:"documentId,omitempty"`
	VersionID  string              `json:"versionId,omitempty"`
	Source     *operationSource    `json:"source,omitempty"`
	ToolID     ToolID              `json:"toolId"`
	Parameters ToolParams          `json:"parameters"`
	Assets     map[string]assetRef `json:"assets,omitempty"`
}

// Run uploads input once and starts every step at once: the first reads the
// input, each next one reads the previous step's output (the API holds it as
// waiting until that output exists). It then waits for the last step and
// returns its result. A failed step returns an *OperationFailedError naming
// the step. With WithoutWait it returns once every step is started; call the
// result's Wait.
//
// Each step's idempotency key is the call's key (WithIdempotencyKey, or a
// generated one) plus the step number, so repeating a call with the same key
// starts nothing twice.
func (p *Pipeline) Run(ctx context.Context, input FileInput, opts ...Option) (*ToolResult, error) {
	if p.err != nil {
		return nil, p.err
	}
	set := p.c.settingsFor(opts)
	runKey := set.idempotencyKey
	if runKey == "" {
		runKey = newIdempotencyKey()
	}
	inner := withoutKey(opts)
	refs, err := p.c.resolveInputs(ctx, flatten([]FileInput{input}), inner)
	if err != nil {
		return nil, err
	}
	if len(refs) != 1 {
		return nil, fmt.Errorf("wellfriend: a pipeline takes one input file, got %d", len(refs))
	}
	ops := make([]*Operation, len(p.steps))
	for i, st := range p.steps {
		body := &chainedOperationRequest{ToolID: st.ToolID(), Parameters: st}
		if i == 0 {
			body.DocumentID, body.VersionID = refs[0].DocumentID, refs[0].VersionID
		} else {
			body.Source = &operationSource{OperationID: ops[i-1].ID}
		}
		if carrier, ok := st.(assetCarrier); ok {
			if body.Assets, err = p.c.resolveAssets(ctx, carrier.toolAssets(), inner); err != nil {
				return nil, err
			}
		}
		var created struct {
			Operation Operation `json:"operation"`
		}
		stepOpts := append(append([]Option(nil), inner...), WithIdempotencyKey(fmt.Sprintf("%s-step-%d", runKey, i+1)))
		if err := p.c.do(ctx, &apiRequest{
			method: http.MethodPost, path: "/document-operations", body: body, idempotent: true, keyInBody: true,
		}, &created, stepOpts); err != nil {
			return nil, fmt.Errorf("wellfriend: pipeline step %d (%s): %w", i+1, st.ToolID(), err)
		}
		ops[i] = &created.Operation
	}
	last := ops[len(ops)-1]
	if set.noWait {
		return &ToolResult{Operation: last, Steps: ops, c: p.c, opts: inner}, nil
	}
	res, err := p.c.DocumentOperations.Wait(ctx, last.ID, inner...)
	if err != nil {
		var failed *OperationFailedError
		if errors.As(err, &failed) {
			return nil, p.c.stepFailure(ctx, p.steps, ops, failed, inner)
		}
		return nil, err
	}
	res.Steps = ops
	return res, nil
}

// stepFailure finds the first step that failed (later steps fail with
// SOURCE_FAILED after it) and reports it.
func (c *Client) stepFailure(ctx context.Context, steps []ToolParams, ops []*Operation, last *OperationFailedError, opts []Option) error {
	for i, op := range ops {
		current, err := c.DocumentOperations.Get(ctx, op.ID, opts...)
		if err != nil {
			break
		}
		if current.State == OperationStateFailed || current.State == OperationStateCancelled {
			failed := operationFailure(current).(*OperationFailedError)
			failed.Step, failed.ToolID = i+1, steps[i].ToolID()
			return failed
		}
	}
	last.Step, last.ToolID = len(steps), steps[len(steps)-1].ToolID()
	return last
}

// Define creates and publishes a named workflow that runs the given steps one
// after another, and returns it. Start runs of it with WorkflowRuns.Create
// and wait for them with WorkflowRuns.Wait. To run steps on a file now, use
// Pipeline instead.
func (s *WorkflowsService) Define(ctx context.Context, name string, steps ...ToolParams) (*Workflow, error) {
	name = strings.TrimSpace(name)
	if name == "" {
		return nil, errors.New("wellfriend: a workflow name is required")
	}
	if err := checkSteps(steps); err != nil {
		return nil, err
	}
	nodes := make([]pipelineStep, len(steps))
	for i, st := range steps {
		nodes[i] = pipelineStep{ID: fmt.Sprintf("step-%d", i+1), ToolID: st.ToolID(), Parameters: st}
		if carrier, ok := st.(assetCarrier); ok {
			assets, err := s.c.resolveAssets(ctx, carrier.toolAssets(), nil)
			if err != nil {
				return nil, err
			}
			nodes[i].Assets = assets
		}
	}
	body := workflowCreateBody{
		Name:        name,
		Description: "Created by the Wellfriend Go SDK.",
		Trigger:     map[string]any{"type": "manual"},
		Graph:       pipelineGraphOf(nodes),
	}
	definition, err := json.Marshal(body)
	if err != nil {
		return nil, err
	}
	// The same definition always maps to the same workflow.
	sum := sha256.Sum256(definition)
	key := "sdk-workflow-" + hex.EncodeToString(sum[:])[:32]
	var created struct {
		Workflow Workflow `json:"workflow"`
	}
	if err := s.c.do(ctx, &apiRequest{
		method: http.MethodPost, path: "/workflows", body: body, idempotent: true, keyInBody: true,
	}, &created, []Option{WithIdempotencyKey(key)}); err != nil {
		return nil, err
	}
	if strings.EqualFold(created.Workflow.Status, "PUBLISHED") {
		return &created.Workflow, nil
	}
	published, err := s.Publish(ctx, created.Workflow.ID)
	if err != nil {
		return nil, err
	}
	return &published.Workflow, nil
}

type pipelineStep struct {
	ID         string              `json:"id"`
	ToolID     ToolID              `json:"toolId"`
	Parameters ToolParams          `json:"parameters"`
	Assets     map[string]assetRef `json:"assets,omitempty"`
}

type workflowCreateBody struct {
	Name        string         `json:"name"`
	Description string         `json:"description,omitempty"`
	Trigger     map[string]any `json:"trigger"`
	Graph       pipelineGraph  `json:"graph"`
}

type pipelineGraph struct {
	SchemaVersion string         `json:"schemaVersion"`
	StartNodeID   string         `json:"startNodeId"`
	Nodes         []pipelineNode `json:"nodes"`
	Edges         []pipelineEdge `json:"edges"`
}

type pipelineNode struct {
	ID            string            `json:"id"`
	Type          string            `json:"type"`
	Action        string            `json:"action,omitempty"`
	Configuration map[string]any    `json:"configuration,omitempty"`
	Input         map[string]string `json:"input,omitempty"`
	Output        map[string]string `json:"output,omitempty"`
}

type pipelineEdge struct {
	From     string            `json:"from"`
	To       string            `json:"to"`
	Mappings []pipelineMapping `json:"mappings,omitempty"`
}

type pipelineMapping struct {
	From string `json:"from"`
	To   string `json:"to"`
}

// pipelineGraphOf lays the steps out as one document operation node each.
// Every step's input starts as the run input ({documentId, versionId}); the
// edge into a step maps the previous operation's output version over it.
func pipelineGraphOf(steps []pipelineStep) pipelineGraph {
	g := pipelineGraph{SchemaVersion: "wellfriend-workflow/v2", StartNodeID: steps[0].ID}
	for i, st := range steps {
		config := map[string]any{"toolId": st.ToolID, "parameters": st.Parameters, "documentIdPath": "documentId", "versionIdPath": "versionId"}
		if len(st.Assets) > 0 {
			config["assets"] = st.Assets
		}
		g.Nodes = append(g.Nodes, pipelineNode{
			ID: st.ID, Type: "action", Action: "document-operations.create", Configuration: config,
			// Mappings may only name declared fields.
			Input:  map[string]string{"documentId": "string", "versionId": "string"},
			Output: map[string]string{"outputDocumentId": "string", "outputVersionId": "string"},
		})
		next := "done"
		if i+1 < len(steps) {
			next = steps[i+1].ID
		}
		edge := pipelineEdge{From: st.ID, To: next}
		if next != "done" {
			edge.Mappings = []pipelineMapping{{From: "outputDocumentId", To: "documentId"}, {From: "outputVersionId", To: "versionId"}}
		}
		g.Edges = append(g.Edges, edge)
	}
	g.Nodes = append(g.Nodes, pipelineNode{ID: "done", Type: "completion"})
	return g
}

// Wait waits for a workflow run to finish and returns its result: the
// outputs of the operation its last tool step ran. It polls with backoff
// (0.5 s growing to 5 s) for up to the wait timeout. A failed or cancelled run
// returns an *OperationFailedError; running out of time returns a
// *WaitTimeoutError.
func (s *WorkflowRunsService) Wait(ctx context.Context, runID string, opts ...Option) (*ToolResult, error) {
	set := s.c.settingsFor(opts)
	deadline := time.Now().Add(set.waitTimeout)
	delay := 500 * time.Millisecond
	for {
		run, err := s.Get(ctx, runID, opts...)
		if err != nil {
			return nil, err
		}
		switch run.State {
		case WorkflowRunStateSucceeded:
			return s.c.runResult(ctx, run, opts)
		case WorkflowRunStateFailed, WorkflowRunStateCancelled:
			return nil, runFailure(run)
		}
		if !time.Now().Add(delay).Before(deadline) {
			return nil, &WaitTimeoutError{RunID: runID, Waited: set.waitTimeout}
		}
		if err := sleepCtx(ctx, delay); err != nil {
			return nil, err
		}
		delay = min(delay*3/2, 5*time.Second)
	}
}

type failureBody struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func runFailure(run *WorkflowRun) error {
	e := &OperationFailedError{State: string(run.State), Run: run}
	var f failureBody
	if json.Unmarshal(run.Error, &f) == nil {
		e.Code, e.Message = f.Code, f.Message
	}
	if e.Code == "" {
		for i := len(run.Steps) - 1; i >= 0; i-- {
			if json.Unmarshal(run.Steps[i].Error, &f) == nil && (f.Code != "" || f.Message != "") {
				e.Code, e.Message = f.Code, f.Message
				break
			}
		}
	}
	return e
}

// runResult finds the operation the run's last tool step ran and loads its
// outputs.
func (c *Client) runResult(ctx context.Context, run *WorkflowRun, opts []Option) (*ToolResult, error) {
	opID := lastOperationID(run)
	if opID == "" {
		return &ToolResult{Run: run, c: c, opts: opts}, nil
	}
	op, err := c.DocumentOperations.Get(ctx, opID, opts...)
	if err != nil {
		return nil, err
	}
	if op.State != OperationStateCompleted {
		if op.State.Terminal() {
			return nil, operationFailure(op)
		}
		res, err := c.DocumentOperations.Wait(ctx, opID, opts...)
		if err != nil {
			return nil, err
		}
		res.Run = run
		return res, nil
	}
	res, err := c.operationResult(ctx, op, opts)
	if err != nil {
		return nil, err
	}
	res.Run = run
	return res, nil
}

// lastOperationID is the operation whose output is the run's result: the one
// a succeeded run names in its output (operationId, beside outputDocumentId
// and outputVersionId), else the operation of its last tool step, whose
// public view is that step's output.
func lastOperationID(run *WorkflowRun) string {
	var named struct {
		OperationID string `json:"operationId"`
	}
	if json.Unmarshal(run.Output, &named) == nil && named.OperationID != "" {
		return named.OperationID
	}
	for i := len(run.Steps) - 1; i >= 0; i-- {
		var out struct {
			Chain *struct {
				Steps []struct {
					OperationID *string `json:"operationId"`
				} `json:"steps"`
			} `json:"chain"`
			Operation *struct {
				ID string `json:"id"`
			} `json:"operation"`
			ID string `json:"id"`
		}
		if json.Unmarshal(run.Steps[i].Output, &out) != nil {
			continue
		}
		if out.Chain != nil {
			for j := len(out.Chain.Steps) - 1; j >= 0; j-- {
				if id := out.Chain.Steps[j].OperationID; id != nil && *id != "" {
					return *id
				}
			}
		}
		if out.Operation != nil && out.Operation.ID != "" {
			return out.Operation.ID
		}
		if out.ID != "" && run.Steps[i].Action != nil && *run.Steps[i].Action == "document-operations.create" {
			return out.ID
		}
	}
	return ""
}
