import React, { useEffect, useState } from "react";
import {
  Check,
  X,
  Send,
  FileCode,
  Layers,
  Upload,
  AlertCircle,
  ArrowRight,
  GitCommit,
  CheckCircle2,
  Play,
  ShieldAlert,
  ChevronRight,
  Loader2,
} from "lucide-react";
import { errorMessage, generateAiGuidedFix, logLedgerChange } from "../lib/api";
import type {
  DebtFinding,
  GuidedRepairPlan,
  RepairStep,
} from "../lib/types";

type Props = {
  finding: DebtFinding;
  onResolved: (resolvedFinding: DebtFinding, updatedFiles?: Record<string, string>) => void;
  onClose: () => void;
  workspaceRoot?: string;
  sourceFiles?: Record<string, string>;
};

export default function ResolutionView({ finding, onResolved, onClose, workspaceRoot, sourceFiles }: Props) {
  const cleanFilePath = finding.file_name.replace(/^file:/, "");
  const plan = finding.structured_plan;
  const guidedPlan: GuidedRepairPlan | null = plan?.guided_plan || null;

  // Ordered steps from guidedPlan, or fallback generated steps
  const plannedSteps: RepairStep[] = guidedPlan?.ordered_steps || [
    {
      order: 1,
      file_path: cleanFilePath,
      phase_name: "Order 1: Interface Contract Preparation",
      action_type: "CONTRACT_VERIFICATION",
      action_title: `Inspect interfaces in ${cleanFilePath}`,
      description: `Verify that changes to resolve '${finding.title || "issue"}' preserve public interfaces and symbol contracts.`,
      proposed_code: `# Contract audit in ${cleanFilePath}\n`,
      diff_summary: `Contract audit in ${cleanFilePath}`,
      reasoning: "Executing contract audit first prevents downstream interface breakages.",
      potential_risks: "Signature divergence breaks callers.",
      status: "pending",
    },
    {
      order: 2,
      file_path: cleanFilePath,
      phase_name: "Order 2: Target File Core Remediation",
      action_type: "CORE_REMEDIATION",
      action_title: `Apply fix in ${cleanFilePath}`,
      description: finding.suggested_fix,
      proposed_code: finding.proposed_code || plan?.proposed_code || `# Fix for ${finding.title}\n`,
      diff_summary: `Fixes ${finding.title}`,
      reasoning: "Remediates the root cause directly in the target component.",
      potential_risks: "Unchecked syntax errors halt module execution.",
      status: "pending",
    },
    {
      order: 3,
      file_path: cleanFilePath,
      phase_name: "Order 3: Automated Test Validation",
      action_type: "TEST_VALIDATION",
      action_title: "Validate syntax, contracts, and regression tests",
      description: "Run AST syntax compilation and regression suite across all affected files.",
      proposed_code: "pytest -v tests/",
      diff_summary: "Automated regression verification",
      reasoning: "Ensures zero regressions before declaring issue resolved.",
      potential_risks: "Silent regressions if tests are not run.",
      status: "pending",
    },
  ];
  const baseSteps: RepairStep[] = plannedSteps.map((step, index) => ({
    ...step,
    order: index + 1,
    phase_name: step.phase_name.replace(/^(Order|Step)\s+\d+:\s*/i, ""),
  }));

  const [activeStepIndex, setActiveStepIndex] = useState(0);
  const [appliedSteps, setAppliedSteps] = useState<Record<number, boolean>>({});
  const [loadingAiGuide, setLoadingAiGuide] = useState(false);
  const [aiGuide, setAiGuide] = useState<{
    model: string;
    explanation: string;
    lineRange?: string;
    steps: RepairStep[];
  } | null>(null);
  const [aiFallbackNote, setAiFallbackNote] = useState<string | null>(null);

  const steps: RepairStep[] = aiGuide?.steps.length ? aiGuide.steps : baseSteps;

  const [isSubmitting, setIsSubmitting] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);

  // Custom resolution notes / optional upload toggle
  const [showCustomInput, setShowCustomInput] = useState(false);
  const [customNotes, setCustomNotes] = useState("");
  const [customFileContent, setCustomFileContent] = useState<string | null>(null);
  const [customFileName, setCustomFileName] = useState<string | null>(null);

  const currentStep = steps[activeStepIndex] || steps[0];

  useEffect(() => {
    setActiveStepIndex(0);
    setAppliedSteps({});
    setAiGuide(null);
    setAiFallbackNote(null);

    const coreStep = baseSteps.find((s) => s.action_type === "CORE_REMEDIATION") || baseSteps[0];
    const baseSource = sourceFiles?.[cleanFilePath] || coreStep?.proposed_code || finding.proposed_code || "";
    if (!baseSource.trim()) return;

    let cancelled = false;
    setLoadingAiGuide(true);

    void generateAiGuidedFix({
      file_path: cleanFilePath,
      issue_title: finding.title || finding.description,
      issue_description: finding.description,
      root_cause: finding.root_cause || "",
      suggested_fix: finding.suggested_fix || "",
      line_number: finding.line_number ?? null,
      source_code: baseSource,
      downstream_files: (guidedPlan?.downstream_impacts || []).map((d) => d.file_path),
      instruction_mode: true,
    })
      .then((res) => {
        if (cancelled) return;
        if (res.success && res.instructions && res.instructions.length > 0) {
          const total = res.instructions.length;
          const mappedSteps: RepairStep[] = res.instructions.map((item, idx) => ({
            order: idx + 1,
            file_path: cleanFilePath,
            phase_name: item.phase || `Step ${idx + 1}`,
            action_type:
              idx === 0
                ? "CONTRACT_VERIFICATION"
                : idx === total - 1
                  ? "TEST_VALIDATION"
                  : "CORE_REMEDIATION",
            action_title: item.title,
            description: item.instruction,
            proposed_code: "",
            diff_summary: item.title,
            reasoning: item.reason || "Maintains existing function contracts and caller expectations.",
            potential_risks: item.risk || "Verify boundary inputs and downstream callers after applying.",
            status: "pending",
          }));
          setAiGuide({
            model: res.model_used || "Ollama",
            explanation: res.explanation,
            lineRange: res.target_line_range || undefined,
            steps: mappedSteps,
          });
        } else {
          setAiFallbackNote(res.error || "Using structured deterministic step-by-step guide.");
        }
      })
      .catch(() => {
        if (!cancelled) {
          setAiFallbackNote("Using structured deterministic step-by-step guide (could not reach guide endpoint).");
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoadingAiGuide(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [finding]);

  const handleApplyStep = (step: RepairStep) => {
    setAppliedSteps((prev) => ({ ...prev, [step.order]: true }));
    setFeedback(`Completed Step ${step.order}: ${step.phase_name}.`);
    if (activeStepIndex + 1 < steps.length) {
      setTimeout(() => setActiveStepIndex((prev) => Math.min(prev + 1, steps.length - 1)), 250);
    }
  };

  const handleFinalResolution = async (followedExact: boolean) => {
    setIsSubmitting(true);
    setFeedback(null);

    const exactCode = finding.proposed_code || plan?.proposed_code || "";
    const hasExactPatch = Boolean(finding.patch || exactCode.trim());
    const hasCustomFile = Boolean(customFileContent && customFileContent.trim());

    const applyToDisk = followedExact ? hasExactPatch : hasCustomFile;
    const newCode = followedExact ? exactCode : (customFileContent || "");

    const details = followedExact
      ? hasExactPatch
        ? `Applied AI suggested resolution: ${finding.title || finding.suggested_fix}`
        : `Logged AI resolution note (manual edit): ${finding.title || finding.suggested_fix}`
      : customNotes
        ? `User Custom Fix: ${customNotes}`
        : `User uploaded updated file: ${customFileName || cleanFilePath}`;

    try {
      await logLedgerChange({
        file_path: cleanFilePath,
        severity: finding.severity.toLowerCase(),
        changed_by: followedExact ? "AI" : "User",
        issue_id: finding.id || `${finding.file_name}:${finding.line_number ?? 0}`,
        details: details,
        previous_code: "",
        new_code: newCode,
        workspace_root: workspaceRoot,
        patch: followedExact ? (finding.patch ?? null) : null,
        apply_to_disk: applyToDisk,
      });

      setFeedback(`Repair saved as one combined history entry${fileChanges.length ? ` (${fileChanges.length} file${fileChanges.length === 1 ? "" : "s"})` : ""}.`);
      setTimeout(() => {
        onResolved(finding, Object.fromEntries(fileChangeMap));
      }, 700);
    } catch (err: any) {
      console.error(err);
      setFeedback(errorMessage(err));
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="resolution-panel animate-fade-in">
      {/* Header */}
      <div className="resolution-header">
        <div className="resolution-title">
          <Layers size={18} color="var(--cyan-400)" />
          <span>Repair plan</span>
        </div>
        <button
          type="button"
          onClick={onClose}
          className="header-action-btn"
          aria-label="Close guide"
        >
          <X size={16} />
        </button>
      </div>

      {/* Target & Severity Info */}
      <div className="repair-file-row">
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <FileCode size={14} color="var(--cyan-400)" />
          <span style={{ fontSize: 13, fontWeight: 600, color: "var(--text-primary)" }}>{cleanFilePath}</span>
          {finding.line_number && <span className="card-line">Line {finding.line_number}</span>}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          {finding.category && (
            <span className={`category-pill ${finding.category.toLowerCase().replace(/\s+/g, "-")}`}>
              {finding.category}
            </span>
          )}
          <span className={`severity-pill ${finding.severity}`}>{finding.severity}</span>
        </div>
      </div>

      <div className="repair-issue-summary">
        <h3>
          {finding.title || finding.description}
        </h3>
        <p>
          {finding.description}
        </p>
      </div>

      {/* Blast Radius */}
      {plan?.blast_radius && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            gap: 6,
            fontSize: 11,
            color: "var(--amber-400)",
            background: "var(--amber-bg)",
            padding: "5px 10px",
            borderRadius: "var(--radius-sm)",
            marginBottom: 12,
            border: "1px solid rgba(251, 191, 36, 0.25)",
          }}
        >
          <AlertCircle size={13} />
          <span>Impact: {plan.blast_radius}</span>
        </div>
      )}

      {/* SECTION 1: KNOWLEDGE GRAPH ROOT CAUSE & DOWNSTREAM IMPACT */}
      <div className="resolution-section-box">
        <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: 6 }}>
          <ShieldAlert size={14} color="var(--cyan-400)" />
          <span style={{ fontSize: 11, fontWeight: 700, color: "var(--cyan-400)", letterSpacing: "0.04em" }}>
            Why this issue matters
          </span>
        </div>

        {(finding.root_cause || (guidedPlan?.knowledge_graph_path?.length ?? 0) > 1 || (guidedPlan?.downstream_impacts?.length ?? 0) > 0) && (
          <details className="repair-context-details">
            <summary>Technical details</summary>
            {finding.root_cause && (
              <p className="repair-root-cause"><strong>Root cause:</strong> {finding.root_cause}</p>
            )}
            {guidedPlan?.knowledge_graph_path && guidedPlan.knowledge_graph_path.length > 1 && (
              <div className="repair-context-block">
                <span className="repair-context-label">Dependency path</span>
                <div className="graph-path-pills">
                  {guidedPlan.knowledge_graph_path.map((node, i) => (
                    <React.Fragment key={node}>
                      <span className={`graph-node-pill ${i === 0 ? "target" : ""}`}>
                        {node.split("/").pop()}
                      </span>
                      {i < guidedPlan.knowledge_graph_path.length - 1 && (
                        <ArrowRight size={12} color="var(--text-muted)" />
                      )}
                    </React.Fragment>
                  ))}
                </div>
              </div>
            )}
            {guidedPlan?.downstream_impacts && guidedPlan.downstream_impacts.length > 0 && (
              <div className="repair-context-block">
                <span className="repair-context-label">Affected components</span>
                <div className="impact-table-wrap">
                  <table className="impact-table">
                    <thead>
                      <tr>
                        <th>Component file</th>
                        <th>Relationship</th>
                        <th>Risk</th>
                      </tr>
                    </thead>
                    <tbody>
                      {guidedPlan.downstream_impacts.map((imp) => (
                        <tr key={imp.file_path}>
                          <td style={{ fontFamily: "var(--font-mono)", fontSize: 10 }}>{imp.file_path}</td>
                          <td>{imp.relationship}</td>
                          <td>
                            <span className={`risk-pill ${imp.risk_level.toLowerCase()}`}>
                              {imp.risk_level}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </details>
        )}
      </div>

      {/* SECTION 2: STRUCTURED ORDERED REPAIR PLAN STEPPER */}
      <div className="resolution-section-box">
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8, flexWrap: "wrap", gap: 6 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
            <GitCommit size={14} color="var(--emerald-400)" />
            <span style={{ fontSize: 11, fontWeight: 700, color: "var(--emerald-400)", letterSpacing: "0.04em" }}>
              Step-by-step repair guide
            </span>
            {aiGuide?.lineRange && (
              <span
                style={{
                  fontSize: 9.5,
                  fontFamily: "var(--font-mono)",
                  padding: "1px 6px",
                  borderRadius: "var(--radius-sm)",
                  background: "rgba(34, 211, 238, 0.12)",
                  border: "1px solid rgba(34, 211, 238, 0.3)",
                  color: "var(--cyan-400)",
                }}
              >
                Focus {aiGuide.lineRange}
              </span>
            )}
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            {loadingAiGuide && (
              <span style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 10, color: "var(--cyan-400)" }}>
                <Loader2 size={11} className="animate-spin" />
                <span>Tailoring instructions with Ollama…</span>
              </span>
            )}
            <span style={{ fontSize: 10, fontFamily: "var(--font-mono)", color: "var(--text-muted)" }}>
              Step {activeStepIndex + 1} of {steps.length}
            </span>
          </div>
        </div>

        {aiGuide?.explanation && (
          <div
            style={{
              fontSize: 11,
              lineHeight: 1.45,
              color: "var(--text-secondary)",
              background: "rgba(34, 211, 238, 0.08)",
              border: "1px solid rgba(34, 211, 238, 0.25)",
              borderRadius: "var(--radius-sm)",
              padding: "6px 9px",
              marginBottom: 8,
            }}
          >
            <strong style={{ color: "var(--cyan-400)" }}>AI Guided Strategy ({aiGuide.model}):</strong>{" "}
            {aiGuide.explanation}
          </div>
        )}
        {!aiGuide && aiFallbackNote && (
          <div style={{ fontSize: 10.5, color: "var(--text-muted)", marginBottom: 8 }}>
            {aiFallbackNote}
          </div>
        )}

        {/* Stepper Tabs */}
        <div className="plan-stepper-tabs">
          {steps.map((st, idx) => {
            const isApplied = appliedSteps[st.order];
            const isActive = activeStepIndex === idx;
            return (
              <button
                key={st.order}
                type="button"
                className={`stepper-tab-btn ${isActive ? "active" : ""} ${isApplied ? "applied" : ""}`}
                aria-label={`Step ${st.order}: ${st.phase_name}`}
                onClick={() => setActiveStepIndex(idx)}
              >
                <span className="step-num" aria-hidden="true">{isApplied ? "✓" : st.order}</span>
              </button>
            );
          })}
        </div>

        {/* Active Step Details (Instruction-focused, no code dumps) */}
        <div className="active-step-card animate-fade-in">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", marginBottom: 8, gap: 8 }}>
            <div>
              <span className="active-step-eyebrow">
                Step {currentStep.order} · {currentStep.phase_name}
              </span>
              <h4 className="active-step-title">{currentStep.action_title}</h4>
            </div>
            <span className="affected-pill">{currentStep.file_path}</span>
          </div>

          <div
            style={{
              fontSize: 11.5,
              color: "var(--text-primary)",
              lineHeight: 1.55,
              marginBottom: 10,
              display: "flex",
              flexDirection: "column",
              gap: 5,
            }}
          >
            {currentStep.description
              .split(/\r?\n/)
              .map((line) => line.trim())
              .filter(Boolean)
              .map((line, i) => (
                <div
                  key={i}
                  style={{
                    padding: "4px 8px",
                    borderRadius: "var(--radius-sm)",
                    background: "rgba(255, 255, 255, 0.025)",
                    borderLeft: "2px solid rgba(52, 211, 153, 0.45)",
                  }}
                >
                  {line}
                </div>
              ))}
          </div>

          {(currentStep.reasoning || currentStep.potential_risks) && (
            <div className="step-meta-box" style={{ marginBottom: 8 }}>
              {currentStep.reasoning && (
                <p>
                  <strong>Why this matters:</strong> {currentStep.reasoning}
                </p>
              )}
              {currentStep.potential_risks && (
                <p>
                  <strong>Watch out for:</strong> {currentStep.potential_risks}
                </p>
              )}
            </div>
          )}

          {/* Action button for this step */}
          <div style={{ marginTop: 10, display: "flex", gap: 8 }}>
            <button
              type="button"
              disabled={isSubmitting}
              onClick={() => handleApplyStep(currentStep)}
              className="btn-apply-step"
            >
              {appliedSteps[currentStep.order] ? (
                <>
                  <CheckCircle2 size={13} color="var(--emerald-400)" />
                  <span>Step Completed</span>
                </>
              ) : (
                <>
                  <Play size={13} />
                  <span>Mark Step Complete</span>
                </>
              )}
            </button>
            {activeStepIndex + 1 < steps.length && (
              <button
                type="button"
                onClick={() => setActiveStepIndex((prev) => prev + 1)}
                className="btn-secondary"
                style={{ fontSize: 11, padding: "5px 10px" }}
              >
                <span>Next Step</span>
                <ChevronRight size={13} />
              </button>
            )}
          </div>
        </div>
      </div>

      {feedback && (
        <div
          style={{
            padding: "8px 12px",
            borderRadius: "var(--radius-sm)",
            fontSize: 12,
            marginBottom: 12,
            background: feedback.includes("✨") || feedback.includes("🎉") || feedback.includes("staged") || feedback.includes("Review complete") || feedback.includes("Repair saved") ? "var(--emerald-bg)" : "var(--red-bg)",
            color: feedback.includes("✨") || feedback.includes("🎉") || feedback.includes("staged") || feedback.includes("Review complete") || feedback.includes("Repair saved") ? "var(--emerald-400)" : "var(--red-400)",
            border: "1px solid rgba(255, 255, 255, 0.1)",
          }}
        >
          {feedback}
        </div>
      )}

      {/* FINAL RESOLUTION ACTIONS */}
      {!showCustomInput ? (
        <div style={{ marginTop: 14 }}>
          <p className="prompt-text">Finish this repair</p>
          <div className="button-row">
            <button
              type="button"
              disabled={isSubmitting}
              onClick={() => handleFinalResolution(true)}
              className="btn-yes"
            >
              <Check size={16} /> Resolve issue
            </button>
            <button
              type="button"
              disabled={isSubmitting}
              onClick={() => setShowCustomInput(true)}
              className="btn-no"
            >
              <Upload size={14} /> Record another fix
            </button>
          </div>
        </div>
      ) : (
        <div className="animate-fade-in" style={{ marginTop: 14 }}>
          <p style={{ fontSize: 12, color: "var(--text-secondary)", marginBottom: 8 }}>
            Describe what you changed differently or upload your updated Python file:
          </p>

          <textarea
            className="custom-input-area"
            value={customNotes}
            onChange={(e) => setCustomNotes(e.target.value)}
            placeholder="e.g. Renamed user_token instead of token_id and added guard clause..."
          />

          <label style={{ display: "block", margin: "8px 0", fontSize: 11, color: "var(--text-secondary)" }}>
            Or upload the updated Python file
            <input
              type="file"
              accept=".py,text/x-python,text/plain"
              onChange={(event) => {
                const file = event.currentTarget.files?.[0];
                if (!file) return;
                setCustomFileName(file.name);
                const reader = new FileReader();
                reader.onload = () => setCustomFileContent(String(reader.result ?? ""));
                reader.onerror = () => setFeedback("Could not read the selected file.");
                reader.readAsText(file);
              }}
            />
            {customFileName && <span style={{ marginLeft: 8 }}>{customFileName}</span>}
          </label>

          <div className="button-row">
            <button
              type="button"
              disabled={isSubmitting}
              onClick={() => handleFinalResolution(false)}
              className="btn-yes"
              style={{ background: "var(--cyan-400)", color: "#07090e" }}
            >
              <Send size={15} /> Log Custom Fix to Ledger
            </button>
            <button
              type="button"
              onClick={() => setShowCustomInput(false)}
              className="header-action-btn"
              style={{ fontSize: 12 }}
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
