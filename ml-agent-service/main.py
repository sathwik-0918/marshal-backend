from dotenv import load_dotenv
load_dotenv()

import os
import traceback
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from generation import sports, mess, academic_calendar, project, crt, timeline
from generation.common import SpecError as GeneratorSpecError
from generation import requirement_extractor, timetable_solver, feedback_extractor, exam_requirements, exam_solver, exam_summary
from schemas import AgentRequest, AgentResponse, GenerationSpec, ExamSpec
from agent.graph import run_agent
from knowledge import store_manager, pdf_utils
from extraction import schedule_extractor
from schemas import AgentRequest, AgentResponse, GenerationSpec, FeedbackConstraint

app = FastAPI(title="MARSHAL ML/Agent Service")

_GENERATORS = {
    "sports": sports, "mess": mess, "academic_calendar": academic_calendar,
    "project": project, "crt": crt, "cultural": timeline.cultural, "custom": timeline.custom,
}


@app.post("/generate/structured/{kind}")
def generate_structured(kind: str, payload: dict):
    module = _GENERATORS.get(kind)
    if not module:
        return {"success": False, "error": "Unknown schedule type"}
    try:
        if payload.get("spec"):
            changes = {k: v for k, v in (payload.get("changes") or {}).items() if k in module.CHANGEABLE}
            spec = module.Spec(**{**payload["spec"], **changes})
            notes = list(payload.get("notes") or [])
            if changes:
                notes.append(f"You changed: {', '.join(changes).replace('_', ' ')}.")
        else:
            text = payload.get("requirement_text") or ""
            if not text.strip():
                return {"success": False, "error": "No requirements provided"}
            spec, notes = module.build_spec(text)
        result = module.solve(spec)
    except GeneratorSpecError as error:
        return {"success": False, "error": str(error)}
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "The planner hit an error. Check the ML service terminal."}
    return {"success": True, **result, "spec": spec.model_dump(), "spec_notes": notes,
            "notes": notes + result["notes"]}



@app.post("/generate/refine")
def refine_timetable(payload: dict):
    try:
        spec = GenerationSpec.model_validate(payload.get("spec") or {})
        feedback_text = payload.get("feedback_text", "")
        rejected = payload.get("rejected_reference_entries", [])
        objective_mode = payload.get("objective_mode", "balanced")
        if not feedback_text.strip():
            return {"success": False, "error": "No feedback provided"}

        prior = [FeedbackConstraint.model_validate(c) for c in payload.get("prior_constraints", [])]
        subjects = sorted({s.subject_name for s in spec.sessions})
        faculty = sorted({f for s in spec.sessions for f in s.faculty})
        sections = sorted({s.section for s in spec.sessions if s.section})
        fb = feedback_extractor.extract_feedback(feedback_text, subjects, faculty, sections)

        solver_constraints = prior + fb.constraints
        result = timetable_solver.refine_with_feedback(spec, rejected, solver_constraints, objective_mode)
        if fb.unrecognized:
            result["unresolved_feedback"] = result.get("unresolved_feedback", []) + [fb.unrecognized]
        result["all_constraints"] = [c.model_dump() for c in solver_constraints if c.constraint_type != "unsupported"]
    except Exception as error:
        print(f"[refine_timetable] failed: {error}")
        return {"success": False, "error": "Couldn't refine this timetable from that feedback."}
    return {"success": True, **result}

@app.post("/generate/explain")
async def explain_timetable(payload: dict):
    try:
        spec = GenerationSpec.model_validate(payload.get("spec") or {})
        reference_entries = payload.get("reference_entries", [])
        target_entry = payload.get("target_entry")
        if not target_entry:
            return {"success": False, "error": "No entry specified"}
        explanation = timetable_solver.explain_placement(spec, reference_entries, target_entry, payload.get("objective_mode", "balanced"))
    except Exception as error:
        print(f"[explain_timetable] failed: {error}")
        return {"success": False, "error": "Couldn't explain this placement."}
    return {"success": True, "explanation": explanation}
