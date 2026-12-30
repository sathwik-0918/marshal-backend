from dotenv import load_dotenv
load_dotenv()

import os
import time
import traceback
from fastapi import FastAPI, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import progress
from datetime import date as Date
import solver_limits
solver_limits.install()
from generation import sports, mess, academic_calendar, project, crt, timeline, change_engine, change_language
from generation.change_assist import smart
from generation.common import SpecError as GeneratorSpecError
from generation import requirement_extractor, timetable_solver, feedback_extractor, exam_requirements, exam_solver
from schemas import AgentRequest, AgentResponse, GenerationSpec, FeedbackConstraint
from agent.graph import run_agent
from knowledge import store_manager, pdf_utils
from extraction import schedule_extractor

# Routes that do slow work (LLM calls, PDF reading, solving) are plain `def` on purpose:
# FastAPI runs them in a thread pool, so one slow request does not freeze all the others.

app = FastAPI(title="MARSHAL ML/Agent Service")

@app.middleware("http")
async def require_key(request, call_next):
    """When ML_SHARED_KEY is set, only the Express server can use this service (and the AI quota)."""
    shared = os.getenv("ML_SHARED_KEY")
    if shared and request.url.path != "/health" and request.headers.get("x-ml-key") != shared:
        return JSONResponse({"success": False, "error": "Not allowed."}, status_code=401)
    progress.start(request.headers.get("x-job-id"))
    return await call_next(request)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("ALLOWED_ORIGIN", "http://localhost:5000")],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/progress/{job_id}")
def job_progress(job_id: str):
    return progress.read(job_id)


@app.post("/agent/process", response_model=AgentResponse)
def process_request(payload: AgentRequest):
    activities = [a.model_dump(by_alias=True) for a in payload.activities]
    reference_entries = [r.model_dump(by_alias=True) for r in payload.reference_entries]
    return run_agent(
        payload.schedule_id, payload.schedule_name, activities, payload.message, reference_entries,
        timetable_spec=payload.timetable_spec, timetable_constraints=payload.timetable_constraints,
    )


@app.post("/knowledge/ingest")
def ingest_knowledge(schedule_id: str = Form(...), file: UploadFile = File(...)):
    content = file.file.read()
    filename = file.filename or "document"
    if filename.lower().endswith(".pdf"):
        text = pdf_utils.extract_text(content, filename)
    else:
        text = content.decode("utf-8", errors="ignore")
    if not text.strip():
        return {"success": False, "error": "No extractable text found in this file"}
    try:
        chunks_added = store_manager.add_text_document(schedule_id, text, source_name=filename)
    except Exception:
        traceback.print_exc()
        return JSONResponse({"success": False, "error": "The document could not be saved. Please try again in a minute."}, status_code=503)
    return {"success": True, "chunksAdded": chunks_added, "filename": filename}


@app.post("/schedule/extract")
def extract_schedule(file: UploadFile = File(...)):
    content = file.file.read()
    filename = file.filename or "document"

    try:
        if filename.lower().endswith(".pdf"):
            result = schedule_extractor.extract_from_pdf(content, filename)
        else:
            text = content.decode("utf-8", errors="ignore")
            if not text.strip():
                return {"success": False, "error": "No extractable text found in this file"}
            result = schedule_extractor.extract_from_text(text)
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "Couldn't read this document as a schedule. Try a clearer file, or enter activities manually."}

    return {"success": True, "extraction": result.model_dump()}


@app.post("/generate/timetable")
def generate_timetable(payload: dict):
    text = payload.get("requirement_text") or ""
    if not text.strip():
        return {"success": False, "error": "No requirements provided"}
    try:
        spec, notes = requirement_extractor.extract_spec(text)
        spec, shared = timetable_solver.for_year(spec, payload.get("year") or "", payload.get("busy") or [])
        notes = notes + shared
        result = timetable_solver.generate_options(spec)
        summary = timetable_solver.section_summary(spec)
        notes = notes + timetable_solver.fill_notes(summary)
    except Exception as error:
        traceback.print_exc()
        return {"success": False, "error": requirement_extractor.friendly_error(error)}
    return {"success": True, "spec": spec.model_dump(), "extraction_notes": notes, "section_summary": summary, **result}


@app.post("/generate/exam")
def generate_exam(payload: dict):
    text = payload.get("requirement_text") or ""
    if not text.strip():
        return {"success": False, "error": "No requirements provided"}
    try:
        options = {
            "min_gap_days": payload.get("min_gap_days"),
            "max_per_day": payload.get("max_per_day"),
            "objective": payload.get("objective") or "compact",
        }
        spec, notes = exam_requirements.build_spec(text, options)
        result = exam_solver.solve(spec)
        result["notes"] = notes + result.get("notes", [])
        result["spec"] = spec.model_dump()
    except exam_requirements.SpecError as error:
        return {"success": False, "error": str(error)}
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "Couldn't generate an exam timetable from this. Try stating subjects, the exam window and sessions more explicitly."}
    return {"success": True, **result}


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


@app.post("/timetable/why")
def timetable_why(payload: dict):
    try:
        return {"success": True, **change_engine.explain(payload.get("entries") or [], str(payload.get("id")))}
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "I couldn't work out the details for that class."}


def _for_dates(asked, changes, entries, dates, today, payload):
    """A temporary change: each chosen date is planned on its own; the weekly timetable stays."""
    named = {d for op in changes for d in [op.get("day"), *op.get("avoid_days", [])] if d}
    results = []
    for on in dates:
        weekday = change_engine.WEEK[Date.fromisoformat(on).weekday()]
        if named and weekday not in named:
            if len(dates) == 1:
                return change_engine.reply("ask", f"You picked a {weekday}, but your message mentions "
                                           f"{', '.join(sorted(named))}. Pick that date, or leave the day out.")
            continue
        outside = (payload.get("busy_dates") or {}).get(on, payload.get("busy") or [])
        result = smart(asked, [{**op, "date": on} for op in changes], entries,
                       lambda o: change_engine.plan_for_date(entries, o, on, today, payload.get("overrides") or [], outside),
                       date=on, outside=outside)
        result["date"] = on
        if result["status"] == "ask":
            if len(dates) > 1:
                result.pop("date", None)  # the answer then applies to the whole range again
            return result
        results.append(result)
    if not results:
        return change_engine.reply("no_change", "None of the chosen dates fall on the day you mentioned.")
    useful = [r for r in results if r["status"] != "no_change"] or results[:1]
    return useful[0] if len(useful) == 1 else {"days": useful}


@app.post("/timetable/change")
def timetable_change(payload: dict):
    try:
        entries, ops = payload.get("entries") or [], payload.get("ops")
        mode = payload.get("mode") or ""  # ask | day | week, chosen by the user before typing
        dates = [d for d in payload.get("dates") or [] if isinstance(d, str)][:7] if mode == "day" else []
        today = payload.get("today") or ""
        previous = payload.get("previous") or ""
        outside = payload.get("busy") or []  # classes of linked departments
        if ops:
            text = payload.get("request") or ""
            ops = [change_language.Op(**op).model_dump() for op in ops]
        else:
            text = (payload.get("request") or "").strip()
            if not text or len(text) > 500:
                return {"success": False, "error": "Please describe the change in up to 500 characters."}
            started = time.monotonic()
            read = change_language.interpret(text, entries, previous, today, mode)
            print(f"[change] the AI read the request in {time.monotonic() - started:.1f}s", flush=True)
            ops = read["ops"]
            if read["ask"]:
                return {"success": True, **change_engine.reply("ask", read["ask"], options=read["options"])}
        asked = f"{previous} {text}"
        changes = [op for op in ops if op["kind"] not in ("show", "free")]
        if mode == "ask" and changes:  # reading only: show the classes, change nothing
            first = changes[0]
            shown = change_engine.answer(entries, {**first, "kind": "show",
                                                   "day": first["day"] or (first["avoid_days"] or [""])[0]}, outside)
            shown["message"] = ("Nothing was changed, because 'Just ask' is on. To change it, choose 'One day' or "
                                "'Every week'. " + shown["message"])
            return {"success": True, **shown, "understood": []}
        if mode == "week":
            changes = [{**op, "date": ""} for op in changes]
        if dates and changes:
            return {"success": True, **_for_dates(asked, changes, entries, dates, today, payload),
                    "understood": [line for line in map(change_language.describe, changes) if line]}
        on = next((op["date"] for op in changes if op["date"]), "")
        outside = (payload.get("busy_dates") or {}).get(on, outside)  # their one-day changes for that date
        planning = time.monotonic()
        if not changes:
            result = change_engine.answer(entries, ops[0], outside)
        elif not on:
            result = smart(asked, changes, entries, lambda o: change_engine.plan(entries, o, outside), outside=outside)
        elif not today:  # the generator preview sends no date
            result = change_engine.reply("impossible", "This is a preview of the weekly timetable. "
                                                       "Save it first, then you can change a single day.")
        else:
            result = smart(asked, changes, entries,
                           lambda o: change_engine.plan_for_date(entries, o, on, today, payload.get("overrides") or [], outside),
                           date=on, outside=outside)
        print(f"[change] planned in {time.monotonic() - planning:.1f}s", flush=True)
        return {"success": True, **result,
                "understood": [line for line in map(change_language.describe, changes) if line]}
    except GeneratorSpecError as error:
        return {"success": False, "error": str(error)}
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "Something went wrong while working that out. Please try saying it another way."}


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
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "Couldn't refine this timetable from that feedback."}
    return {"success": True, **result}


@app.post("/generate/explain")
def explain_timetable(payload: dict):
    try:
        spec = GenerationSpec.model_validate(payload.get("spec") or {})
        reference_entries = payload.get("reference_entries", [])
        target_entry = payload.get("target_entry")
        if not target_entry:
            return {"success": False, "error": "No entry specified"}
        explanation = timetable_solver.explain_placement(spec, reference_entries, target_entry, payload.get("objective_mode", "balanced"))
    except Exception:
        traceback.print_exc()
        return {"success": False, "error": "Couldn't explain this placement."}
    return {"success": True, "explanation": explanation}
