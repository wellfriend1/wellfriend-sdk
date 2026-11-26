package wellfriend

import (
	"context"
	"net/http"
	"testing"
)

// The shapes the server stores. Each step's output is the public
// operation view of its job; a run that succeeded names its result
// operation (operationId, outputDocumentId, outputVersionId) and holds every
// step's output under steps.
func TestWorkflowRunWaitReturnsTheResultTheRunOutputNames(t *testing.T) {
	step1, step2 := operationJSON("op_1", "completed"), operationJSON("op_2", "completed")
	step2["toolId"], step2["inputVersionId"] = "rotate-pdf", "ver_2"
	action := "document-operations.create"
	steps := []any{
		map[string]any{"id": "wfstep_d", "nodeId": "done", "nodeType": "completion", "state": "SUCCEEDED", "output": map[string]any{"completed": true}},
		map[string]any{"id": "wfstep_1", "nodeId": "step-1", "nodeType": "action", "action": action, "state": "SUCCEEDED", "output": step1},
		map[string]any{"id": "wfstep_2", "nodeId": "step-2", "nodeType": "action", "action": action, "state": "SUCCEEDED", "output": step2},
	}
	for name, output := range map[string]map[string]any{
		"named":     {"outputDocumentId": "doc_1", "outputVersionId": "ver_2", "operationId": "op_2", "steps": map[string]any{"step-1": step1, "step-2": step2}},
		"last step": {"steps": map[string]any{"step-1": step1, "step-2": step2}},
	} {
		t.Run(name, func(t *testing.T) {
			noSleep(t)
			api := pipelineAPI(t, "completed")
			api.handle("GET /api/v2/workflow-runs/wfrun_9", func(w http.ResponseWriter, r *http.Request) {
				writeJSON(w, http.StatusOK, map[string]any{"run": map[string]any{"id": "wfrun_9", "workflowId": "wf_1", "workflowVersionId": "wfver_1", "state": "SUCCEEDED", "idempotencyKey": "k", "createdAt": "2026-11-24T10:00:00Z", "output": output, "steps": steps}})
			})
			res, err := api.client().WorkflowRuns.Wait(context.Background(), "wfrun_9")
			if err != nil {
				t.Fatal(err)
			}
			if res.Operation == nil || res.Operation.ID != "op_2" || res.Run == nil || res.Run.ID != "wfrun_9" || res.Output() == nil || res.Output().VersionID == nil || *res.Output().VersionID != "ver_9" {
				t.Fatalf("result %+v", res)
			}
			if len(api.calls("GET", "/api/v2/document-operations/op_1")) != 0 {
				t.Fatal("only the result operation is read")
			}
		})
	}
}
