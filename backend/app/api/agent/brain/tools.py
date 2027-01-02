"""Tool catalogue offered to the model: JSON schemas, categories and handlers.

Categories drive limits and the settings UI:
  read        – inspect the dashboard (no side effects)
  propose     – suggest a change the owner accepts or rejects (notes, concept tree, profile, goals)
  act         – change something directly (reminders, tasks, calendar, new concepts/notes); undoable
  communicate – talk to the owner (chat, weekly review) or manage the agent's own memory
"""
from agent.brain import read_tools as r
from agent.brain import write_tools as w
from agent import gym
from agent import healthcare
from agent import pomodoro_control as pomodoro
from agent import review_cards as review

S, I, N = {"type": "string"}, {"type": "integer"}, {"type": "number"}
IDS = {"type": "array", "items": I}
AREA = {"type": "string", "enum": ["study", "career", "health", "project", "personal"]}
METRIC = {"type": "string", "enum": ["recall", "focus_hours_per_week", "gym_sessions_per_week", "sleep_hours_avg",
                                     "math_score_per_min", "applications_sent", "weight_kg"]}
GOAL_PROPS = {"title": S, "description": S, "area": AREA, "priority": {"type": "integer", "enum": [1, 2, 3]},
              "target_date": S, "metric_type": METRIC, "metric_target": N,
              "concept_ids": IDS, "project_ids": IDS, "application_ids": IDS, "reason": S}

# name -> (category, handler, description, properties, required)
_CATALOGUE = {
    # --- read ---
    "goals": ("read", r.t_goals, "The owner's profile and goals with measured progress (and last week's snapshot).", {}, []),
    "search_notes": ("read", r.t_search_notes, "Full-text search over Intel concepts and blocks.",
                     {"query": S, "limit": I}, ["query"]),
    "read_concept": ("read", r.t_read_concept, "A concept: its path, children, blocks (content) and recall.",
                     {"concept_id": I}, ["concept_id"]),
    "read_block": ("read", r.t_read_block, "A block's full markdown, its review cards and who edited it last.",
                   {"block_id": I}, ["block_id"]),
    "concept_tree": ("read", r.t_concept_tree, "The Intel concept tree (id, name, parent, number of blocks).", {}, []),
    "list_issues": ("read", r.t_list_issues, "Problems found by cheap detectors (incomplete/thin blocks, empty "
                    "concepts, broken links, weak explanations, fading concepts, duplicates, undocumented projects).",
                    {"kind": S, "limit": I}, []),
    "review_stats": ("read", r.t_review_stats, "Spaced-repetition state: due cards, retention, weakest concepts.", {}, []),
    "list_review_cards": ("read", review.list_cards, "List cards with IDs, status, reps, lapses and question/answer "
                          "previews. Filter by query, concept, block or status; paginate using next_after_id until "
                          "null. Use read_review_card to read the full text.",
                          {"query": S, "concept_id": I, "project_id": I, "block_id": I, "status": S,
                           "after_id": I, "limit": I}, []),
    "read_review_card": ("read", review.read_card, "Read one review card's complete question or answer. "
                         "For long text follow next_offset until null.", {"card_id": I,
                          "field": {"type": "string", "enum": ["question", "answer"]}, "offset": I},
                         ["card_id", "field"]),
    "get_review_settings": ("read", review.get_settings, "Read spaced-repetition settings.", {}, []),
    "review_generation_jobs": ("read", review.generation_jobs, "Inspect recent card-generation jobs and worker "
                               "status for a block; pending is not complete.", {"block_id": I}, ["block_id"]),
    "schedule": ("read", r.t_schedule, "Calendar events and today's tasks for the next days.", {"days": I}, []),
    "recurring_tasks": ("read", r.t_recurring_tasks, "List active recurring task schedules and their occurrence "
                        "templates. These are tasks, not calendar events. Search by a word in the actual task "
                        "name; if no match, try a shorter term or list without a query before concluding it "
                        "does not exist. Use next_offset for more pages.", {"query": S, "offset": I}, []),
    "find_calendar_events": ("read", r.t_find_calendar_events, "Search all future calendar events by title substring "
                             "without generating occurrences. Use next_offset for more pages. Matching template IDs "
                             "are ambiguous, and no match does not prove an event is manual.",
                             {"query": S, "offset": I}, ["query"]),
    "calendar_templates": ("read", r.t_calendar_templates, "List weekly calendar templates, including inactive ones. "
                           "Monday=0; these are distinct from recurring series.", {}, []),
    "calendar_series": ("read", r.t_calendar_series, "List recurring calendar series and their edits. "
                        "current_edit replaces base fields today; latest_edit may instead be scheduled for later. "
                        "These are distinct from weekly templates; inspect before editing a series. Filter by title "
                        "with query, and use next_offset for further pages.", {"query": S,
                        "include_inactive": {"type": "boolean"}, "offset": I}, []),
    "focus_stats": ("read", r.t_focus_stats, "Pomodoro focus hours per project and how many Intel blocks document "
                    "each one.", {"days": I}, []),
    "current_pomodoro": ("read", pomodoro.current, "Current Pomodoro, timer, focus and expectations.", {}, []),
    "projects": ("read", r.t_projects, "Active projects with recent focus hours and linked Intel concepts.", {}, []),
    "library": ("read", r.t_library, "Library items (papers, books, courses...): recent ones, or search by text / "
                "filter by status (e.g. reading, done, to_read).", {"query": S, "status": S, "limit": I}, []),
    "read_library_item": ("read", r.t_read_library_item, "A Library item with its summary, the owner's reading "
                          "notes, highlights and tags.", {"item_id": I}, ["item_id"]),
    "search_sources": ("read", r.t_search_sources, "Full-text search over ingested source documents (Knowledge "
                       "Engine). Use it to ground what you write in real sources.",
                       {"query": S, "limit": I}, ["query"]),
    "welfare_today": ("read", r.t_welfare_today, "Today's Welfare Index breakdown (water, exercise, nutrition, "
                      "mental, study, memory).", {}, []),
    "health": ("read", r.t_health, "Recent health data: gym sessions, water, weight, sleep/stress journal and "
               "today's menu.", {"days": I}, []),
    "gym_exercises": ("read", gym.catalog, "Find the owner's gym routines and available exercises, including their "
                      "routine_exercise_id. Search by exercise or routine name; if a search misses, try another "
                      "term or list all pages. Distinguish duplicate names in different routines; ask if unclear.",
                      {"query": S, "routine_id": I, "limit": I, "offset": I}, []),
    "gym_history": ("read", gym.history, "Read recorded gym sessions, exercises and individual sets. Defaults to "
                    "the last 30 days; use date YYYY-MM-DD for a specific day. Follow next_offset for more pages. "
                    "Inspect the target date and exercise before logging to avoid duplicating sets.",
                    {"date": S, "routine_exercise_id": I, "limit": I, "offset": I}, []),
    "mental_today": ("read", healthcare.mental_today, "Today's full wellbeing entries including the journal.", {}, []),
    "health_menu": ("read", healthcare.menu, "Weekly menu and today's meal completion.", {}, []),
    "shopping_list": ("read", healthcare.shopping, "Shopping list and available items.", {}, []),
    "math_stats": ("read", r.t_math_stats, "Mental-math trainer: recent sessions and weakest operations.", {}, []),
    "careers": ("read", r.t_careers, "Job search: active applications (status, deadlines), best unreviewed "
                "opportunities by fit (with skill gaps) and the owner's skills.", {}, []),
    "news": ("read", r.t_news, "Top-ranked RSS articles (ml, markets, quant, politics).",
             {"category": S, "limit": I}, []),
    # --- propose (the owner accepts or rejects) ---
    "patch_block": ("propose", w.t_patch_block, "PROPOSE a small, exact edit of one of the owner's notes: replace "
                    "ONE occurrence of `find` with `replace`. Not applied until he accepts. For longer changes use "
                    "request_writing.", {"block_id": I, "find": S, "replace": S, "reason": S},
                    ["block_id", "find", "replace", "reason"]),
    "request_writing": ("propose", w.t_request_writing, "Ask the local writer model (owner's Mac) to write long "
                        "content with your precise instructions: 'complete' or 'rewrite' an existing note -> a "
                        "PROPOSAL he reviews; 'create' the first note of an empty concept -> added directly, "
                        "marked as written by you.",
                        {"kind": {"type": "string", "enum": ["complete", "rewrite", "create"]}, "block_id": I,
                         "concept_id": I, "instructions": S}, ["kind", "instructions"]),
    "move_concept": ("propose", w.t_move_concept, "PROPOSE moving a concept under a new parent (null = top level).",
                     {"concept_id": I, "new_parent_id": I, "reason": S}, ["concept_id", "reason"]),
    "propose_profile": ("propose", w.t_propose_profile, "PROPOSE a new version of the owner's 'about me' text "
                        "(full text, his voice, concise).", {"about": S, "reason": S}, ["about", "reason"]),
    "propose_goal": ("propose", w.t_propose_goal, "PROPOSE a new goal (priority 1 = highest; target_date "
                     "YYYY-MM-DD; optional metric; link the Intel concepts / projects / job applications it depends "
                     "on).", GOAL_PROPS, ["title", "area", "reason"]),
    "propose_goal_update": ("propose", w.t_propose_goal_update, "PROPOSE changes to an existing goal (only the "
                            "fields that change; status done or archived to close it).",
                            {"goal_id": I, "status": {"type": "string", "enum": ["active", "done", "archived"]},
                             **GOAL_PROPS}, ["goal_id", "reason"]),
    # --- act (direct, undoable) ---
    "create_concept": ("act", w.t_create_concept, "Create a new (empty) concept under a parent. Follow with "
                       "request_writing(create).", {"name": S, "parent_id": I, "reason": S}, ["name", "reason"]),
    "link_concept_project": ("act", w.t_link_concept_project, "Link an Intel concept to a project (metadata only).",
                             {"concept_id": I, "project_id": I}, ["concept_id", "project_id"]),
    "create_reminder": ("act", w.t_create_reminder, "Show the owner a short reminder (dashboard + watch). "
                        "Actionable, max 120 chars.", {"text": S, "block_id": I, "concept_id": I}, ["text"]),
    "create_task": ("act", w.t_create_task, "Add a one-off task to the owner's daily tasks.",
                    {"title": S, "date": S,
                     "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening"]}}, ["title"]),
    "stop_recurring_tasks": ("act", w.t_stop_recurring_tasks, "Disable all active recurring schedules for specific "
                             "task IDs after the owner requests it. Use recurring_tasks first to identify them. "
                             "Existing occurrences, including today, and task history remain unchanged.",
                             {"task_ids": IDS}, ["task_ids"]),
    "create_review_card": ("act", review.create_card, "Create a review card grounded in a specific Intel block "
                           "when the owner requests it. It is not a review and does not invent a rating.",
                           {"block_id": I, "question": S, "answer": S}, ["block_id", "question", "answer"]),
    "update_review_card": ("act", review.update_card, "Edit an AI/agent card's question or answer, or "
                           "suspend/reactivate a card. Inspect the card first. Suspend duplicates by default to "
                           "preserve review history. Never invent grades. Other sources can only change status.",
                           {"card_id": I, "question": S, "answer": S,
                            "status": {"type": "string", "enum": ["active", "suspended"]}}, ["card_id"]),
    "delete_review_card": ("act", review.delete_card, "Permanently delete an AI/agent card AND its review history. "
                           "Irreversible. Only when the owner explicitly requests permanent deletion of the card "
                           "and its history in chat. Otherwise suspend it.", {"card_id": I}, ["card_id"]),
    "regenerate_review_cards": ("act", review.regenerate_cards, "Queue card regeneration for one requested block. "
                                "It can rewrite or retire AI cards; it is asynchronous and cannot be undone. "
                                "Report that it is queued, not completed.", {"block_id": I}, ["block_id"]),
    "update_review_settings": ("act", review.review_settings, "Update only the explicitly requested review settings.",
                               {"desired_retention": N, "new_per_day": I, "max_reviews": I}, []),
    "log_water": ("act", w.t_log_water, "Record today's water only when the owner reports drinking it. "
                  "Use amount with the explicit quantity in ml, or goal when the owner says they reached the "
                  "daily goal; goal adds only the amount still missing. Never guess a quantity.",
                  {"mode": {"type": "string", "enum": ["amount", "goal"]}, "amount_ml": I}, ["mode"]),
    "log_gym_sets": ("act", gym.log_sets, "Record exercises the owner says they performed, in the existing gym log. "
                     "First inspect gym_exercises and gym_history for the date; choose the correct exercise ID, "
                     "ask if ambiguous, and do not invent sets, reps, weight, or dates. Each set needs a unique "
                     "set_number and reported reps or weight; weight is in kg, omit unknown fields. Uses the latest "
                     "session on that date or creates one from the exercise's routine. Existing set numbers are "
                     "never overwritten; for additional sets continue numbering after those already logged. "
                     "Only confirm after success.",
                     {"routine_exercise_id": I, "date": S,
                      "sets": {"type": "array", "items": {"type": "object",
                          "properties": {"set_number": I, "weight": N, "reps": I, "rir": I, "notes": S},
                          "required": ["set_number"]}}}, ["routine_exercise_id", "sets"]),
    "start_pomodoro": ("act", pomodoro.start, "Start a Pomodoro only at the owner's request in chat. "
                       "Inspect current_pomodoro first; never replace an active session. project_id is optional; "
                       "inspect projects and ask if ambiguous. Optional study_seconds and rest_seconds set durations "
                       "for this session only; omit unspecified values to use the defaults of 3 hours and 30 minutes. "
                       "Convert requested minutes or hours to whole seconds. Cannot be undone.",
                       {"project_id": I, "study_seconds": I, "rest_seconds": I}, []),
    "change_pomodoro_time": ("act", pomodoro.change_time, "Change the remaining time of the current session's "
                             "study or rest timer at the owner's request. Inspect current_pomodoro first. "
                             "Use set for an exact remaining time, add or subtract for relative adjustments; "
                             "seconds is a nonnegative whole number. Convert minutes or hours to seconds. "
                             "Ask if the target or whether the requested time is remaining is unclear. "
                             "Does not switch timers or change future sessions. Cannot be undone.",
                             {"target": {"type": "string", "enum": ["study", "rest"]},
                              "operation": {"type": "string", "enum": ["set", "add", "subtract"]},
                              "seconds": I}, ["target", "operation", "seconds"]),
    "change_pomodoro_state": ("act", pomodoro.change_state, "At the owner's request switch the active Pomodoro "
                              "between study and rest. This pauses one timer and starts the other; it is not a full "
                              "pause. Inspect current_pomodoro first. Cannot be undone.",
                              {"target": {"type": "string", "enum": ["study", "rest"]}}, ["target"]),
    "change_pomodoro_focus": ("act", pomodoro.change_focus, "At the owner's request change the active Pomodoro's "
                              "focus to a known project/task ID, or omit project_id for manual focus. Inspect "
                              "projects first; ask if ambiguous. Cannot be undone.", {"project_id": I}, []),
    "end_pomodoro": ("act", pomodoro.end, "End the active Pomodoro only when the owner requests it. "
                     "Inspect current_pomodoro first. This ends and records the session; cannot be undone.", {}, []),
    "log_weight": ("act", healthcare.log_weight, "Record the owner's explicitly reported weight in kg today; "
                   "do not infer values or dates.", {"weight": N}, ["weight"]),
    "update_mental": ("act", healthcare.update_mental, "Change only explicitly reported fields in today's "
                      "wellbeing log. Inspect mental_today first. Stress is 1-5, sleep_hours is 0-24, "
                      "journal_note replaces the existing text; never invent or paraphrase private notes.",
                      {"sleep_hours": N, "stress": I, "journal_note": S}, []),
    "set_menu": ("act", healthcare.set_menu, "At the owner's request set or delete one weekly menu entry. "
                 "Inspect health_menu first; weekday is Monday=0, Sunday=6. This is a recurring weekly menu, "
                 "not a one-day meal. Ask if that scope is unclear.",
                 {"weekday": I, "occurrence": {"type": "string", "enum": ["morning", "afternoon", "evening"]},
                  "operation": {"type": "string", "enum": ["set", "delete"]}, "name": S},
                 ["weekday", "occurrence", "operation"]),
    "set_meal_completion": ("act", healthcare.set_meal, "Set today's meal completion to an explicitly requested "
                            "true or false; inspect health_menu first. Do not infer completion.",
                            {"occurrence": {"type": "string", "enum": ["morning", "afternoon", "evening"]},
                             "completed": {"type": "boolean"}}, ["occurrence", "completed"]),
    "change_shopping": ("act", healthcare.change_shopping, "Add or remove exactly one explicitly requested item "
                        "from the shopping list; inspect shopping_list first and use its exact item name when removing.",
                        {"item": S, "operation": {"type": "string", "enum": ["add", "remove"]}},
                        ["item", "operation"]),
    "change_gym_set": ("act", healthcare.change_gym_set, "Update or delete exactly one existing gym set when "
                       "explicitly requested. Inspect gym_history first to identify set_id; ask if ambiguous. "
                       "Update only reported fields, leave the rest unchanged. Deletion removes that set.",
                       {"set_id": I, "operation": {"type": "string", "enum": ["update", "delete"]},
                        "weight": N, "reps": I, "rir": I, "notes": S}, ["set_id", "operation"]),
    "create_calendar_event": ("act", w.t_create_calendar_event, "Create a one-time event only if the owner requested it. Overlaps are allowed and "
                              "returned in conflicts; tell the owner about them and suggest adjustments. "
                              "conflict_count and conflicts_omitted indicate when not all are listed.",
                              {"title": S, "date": S, "start": S, "duration_minutes": I},
                              ["title", "date", "start"]),
    "create_recurring_event": ("act", w.t_create_recurring_event, "Create a recurring calendar series only when the owner requested it. Use only "
                               "when the owner specifies the pattern; ask whether it ends if unclear. Set "
                               "repeat_forever=true for an indefinite series, otherwise give end_date. "
                               "Weekly weekdays use Monday=0 through Sunday=6. Overlaps are allowed; tell the owner "
                               "about returned conflicts and offer to change either event. Only the stated initial "
                               "window is checked for conflicts.",
                               {"title": S, "start_date": S, "start": S, "duration_minutes": I,
                                "frequency": {"type": "string", "enum": ["daily", "weekly", "monthly", "yearly"]},
                                "interval": I, "weekdays": IDS, "repeat_forever": {"type": "boolean"}, "end_date": S},
                               ["title", "start_date", "start", "duration_minutes", "frequency", "repeat_forever"]),
    "edit_recurring_event": ("act", w.t_edit_recurring_event, "Edit a specific recurring calendar series, only as "
                             "requested by the owner. First inspect calendar_series and identify the correct ID. "
                             "Change only requested fields; use repeat_forever=true to remove an end date. "
                             "The original start date remains the anchor for intervals and monthly/yearly dates. "
                             "Weekly weekdays use Monday=0 to Sunday=6. Past events and individual exceptions are "
                             "preserved. Report the effective date, preserved exceptions and any conflicts. "
                             "Check similar_series for potentially duplicated series.",
                             {"recurrence_id": I, "title": S, "start": S, "duration_minutes": I,
                              "frequency": {"type": "string", "enum": ["daily", "weekly", "monthly", "yearly"]},
                              "interval": I, "weekdays": IDS, "end_date": S, "repeat_forever": {"type": "boolean"},
                              "effective_date": S}, ["recurrence_id"]),
    "reschedule_calendar_event": ("act", w.t_reschedule_calendar_event, "Move one existing event or one occurrence "
                                  "only after the owner explicitly requests that specific change in chat. "
                                  "Keep its duration; any overlaps are returned in conflicts.",
                                  {"item_id": I, "date": S, "start": S}, ["item_id", "date", "start"]),
    "delete_calendar_event": ("act", w.t_delete_calendar_event, "Delete exactly one event or one occurrence when "
                              "the owner requests it. This does not stop its series or weekly template.",
                              {"item_id": I}, ["item_id"]),
    "delete_matching_calendar_events": ("act", w.t_delete_matching_calendar_events, "Delete all future events whose "
                                        "title contains query, only when requested. Recorded series and matches to "
                                        "known weekly templates are preserved, including inactive templates. "
                                        "Other events may still be recurring with unknown provenance: require explicit "
                                        "owner authorization to delete matches of unknown origin. "
                                        "Inspect find_calendar_events first; report preserved ambiguous events. "
                                        "Refuses more than 500 matching events.",
                                        {"query": S}, ["query"]),
    "stop_weekly_templates": ("act", w.t_stop_weekly_templates, "Stop weekly templates and remove matching future "
                              "events only if the owner requested this. Matches may include manually created events. "
                              "Use exclude_item_ids to preserve specific matches. Past events and newer recurring "
                              "series are not changed.",
                              {"template_ids": IDS, "exclude_item_ids": IDS}, ["template_ids"]),
    "replace_weekly_templates": ("act", w.t_replace_weekly_templates, "Atomically replace selected weekly templates "
                                 "and matching future events with a new recurring series. First inspect templates; "
                                 "matching events may be manual and require explicit owner acceptance before removal. "
                                 "Use exclude_item_ids to preserve matches. The new series must start today at a "
                                 "future time. Report conflicts, removed and preserved events.",
                                 {"template_ids": IDS, "exclude_item_ids": IDS, "title": S, "start_date": S,
                                  "start": S, "duration_minutes": I,
                                  "frequency": {"type": "string", "enum": ["daily", "weekly", "monthly", "yearly"]},
                                  "interval": I, "weekdays": IDS, "repeat_forever": {"type": "boolean"}, "end_date": S},
                                 ["template_ids", "title", "start_date", "start", "duration_minutes",
                                  "frequency", "repeat_forever"]),
    # --- communicate / memory ---
    "reply": ("communicate", w.t_reply, "Send a message to the owner (dashboard chat). Answer his questions with "
              "it; outside a conversation use it sparingly.", {"text": S}, ["text"]),
    "weekly_review": ("communicate", w.t_weekly_review, "Post the weekly review (markdown, concise): per active goal "
                      "the progress vs last week, what is at risk and the single next step; then the plan for the "
                      "week. Once a week.", {"text": S}, ["text"]),
    "remember": ("communicate", w.t_remember, "Save a note in your long-term memory (owner preferences, plans "
                 "across sessions).", {"text": S}, ["text"]),
    "forget": ("communicate", w.t_forget, "Delete an obsolete memory entry.", {"memory_id": I}, ["memory_id"]),
}


def tool_spec(name, description, properties=None, required=None):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


FINISH = tool_spec("finish", "End the session with a one-sentence summary of what you did and why.",
                   {"summary": S}, ["summary"])
TOOLS = [tool_spec(name, desc, props, req) for name, (_, _, desc, props, req) in _CATALOGUE.items()] + [FINISH]
HANDLERS = {name: spec[1] for name, spec in _CATALOGUE.items()}
CATEGORY = {name: spec[0] for name, spec in _CATALOGUE.items()}
# Writes count against the per-session/per-day limits and can be paused by owner feedback.
WRITE_TOOLS = {name for name, cat in CATEGORY.items() if cat in ("propose", "act")}
# Tools the owner can switch off from the dashboard (finish and reply are always available).
TOGGLEABLE_TOOLS = [name for name in _CATALOGUE if name != "reply"]

# Owner-facing names and descriptions for the settings screen (the ones above are written for the model).
UI_TEXT = {
    "goals": ("Goals & progress", "Your profile, goals and how they are progressing."),
    "search_notes": ("Search notes", "Full-text search in Intel."),
    "read_concept": ("Read concepts", "A concept with its notes and how well you remember it."),
    "read_block": ("Read notes", "A note in full, with its review cards and edit history."),
    "concept_tree": ("Concept tree", "How your Intel concepts are organised."),
    "list_issues": ("Note issues", "Unfinished or thin notes, broken links, duplicates, fading concepts."),
    "review_stats": ("Review stats", "Due cards, retention and your weakest concepts."),
    "list_review_cards": ("Find review cards", "Search cards and inspect their review progress."),
    "read_review_card": ("Read review cards", "Read a card's full question or answer."),
    "get_review_settings": ("Review settings", "Read your spaced-repetition settings."),
    "review_generation_jobs": ("Card generation status", "Inspect card-generation jobs and worker status."),
    "schedule": ("Calendar & tasks", "Your upcoming events and today's tasks."),
    "recurring_tasks": ("Recurring tasks", "Inspect active recurring task schedules and templates."),
    "find_calendar_events": ("Search calendar", "Find future events across the calendar without generating them."),
    "calendar_templates": ("Weekly templates", "Read recurring weekly calendar templates."),
    "calendar_series": ("Recurring series", "Read recurring calendar series and their latest edits."),
    "focus_stats": ("Focus time", "Pomodoro hours per project."),
    "current_pomodoro": ("Current Pomodoro", "Inspect the current timer and focus."),
    "projects": ("Projects", "Active projects, focus time and linked concepts."),
    "library": ("Library", "Papers and books you are reading or have read."),
    "read_library_item": ("Library details", "Summaries, your reading notes and highlights."),
    "search_sources": ("Source documents", "Search ingested papers and PDFs to ground what it writes."),
    "welfare_today": ("Welfare Index", "Today's wellbeing score and its components."),
    "health": ("Health data", "Gym, water, weight, sleep and stress journal, menu."),
    "gym_exercises": ("Gym exercises", "Find available routines and their exercises."),
    "gym_history": ("Gym history", "Inspect logged workouts, exercises and sets."),
    "mental_today": ("Wellbeing entry", "Read today's sleep, stress and journal entry."),
    "health_menu": ("Weekly menu", "Read the weekly menu and today's meal tracking."),
    "shopping_list": ("Shopping list", "Read the shopping list and available items."),
    "math_stats": ("Math trainer", "Mental-math sessions and weakest operations."),
    "careers": ("Careers", "Applications, deadlines and matching opportunities."),
    "news": ("News", "Top articles from your RSS feeds."),
    "patch_block": ("Small note edits", "Suggest a precise fix in one of your notes."),
    "request_writing": ("Write notes", "Suggest completions or rewrites (written by your Mac); may write the first note of an empty concept."),
    "move_concept": ("Reorganise concepts", "Suggest moving a concept in the tree."),
    "propose_profile": ("Update your profile", "Suggest changes to your 'About you'."),
    "propose_goal": ("New goals", "Suggest new goals."),
    "propose_goal_update": ("Goal changes", "Suggest changing, closing or archiving a goal."),
    "create_concept": ("Create concepts", "Add new empty concepts to Intel."),
    "link_concept_project": ("Link concepts to projects", "Connect Intel concepts with the projects they belong to."),
    "create_reminder": ("Reminders", "Show reminders on the dashboard and your watch."),
    "create_task": ("Tasks", "Add one-off tasks to your daily list."),
    "stop_recurring_tasks": ("Stop recurring tasks", "Disable requested recurring task schedules, preserving existing tasks."),
    "create_review_card": ("Create review cards", "Create a requested card from an Intel note."),
    "update_review_card": ("Edit review cards", "Edit, suspend or reactivate review cards."),
    "delete_review_card": ("Delete review cards", "Permanently delete explicitly requested cards and review history."),
    "regenerate_review_cards": ("Regenerate review cards", "Request card regeneration for an Intel note."),
    "update_review_settings": ("Change review settings", "Change requested spaced-repetition settings."),
    "log_water": ("Water intake", "Record an explicitly reported amount or completion of today's water goal."),
    "log_gym_sets": ("Gym sets", "Record reported exercise sets in the gym log."),
    "start_pomodoro": ("Start Pomodoro", "Start a requested Pomodoro."),
    "change_pomodoro_time": ("Change timer duration", "Adjust remaining study or rest time for the current session."),
    "change_pomodoro_state": ("Switch timer", "Switch between study and rest."),
    "change_pomodoro_focus": ("Change focus", "Change the current Pomodoro focus."),
    "end_pomodoro": ("End Pomodoro", "End the current Pomodoro."),
    "log_weight": ("Log weight", "Record an explicitly reported weight."),
    "update_mental": ("Update wellbeing", "Update explicitly requested sleep, stress or journal fields."),
    "set_menu": ("Change weekly menu", "Change or remove a requested recurring weekly meal."),
    "set_meal_completion": ("Track meals", "Set today's requested meal completion."),
    "change_shopping": ("Change shopping list", "Add or remove a requested shopping item."),
    "change_gym_set": ("Edit gym sets", "Update or remove a specific recorded set."),
    "create_calendar_event": ("Calendar blocks", "Create requested events after an independent intent check."),
    "create_recurring_event": ("Recurring calendar events", "Create requested repeating events after an independent intent check."),
    "edit_recurring_event": ("Edit recurring events", "Edit a requested calendar series after an independent intent check."),
    "reschedule_calendar_event": ("Reschedule events", "Move requested events after an independent intent check."),
    "delete_calendar_event": ("Delete events", "Delete a requested event after an independent intent check."),
    "delete_matching_calendar_events": ("Delete matching events", "Delete requested future events, protecting known recurring events."),
    "stop_weekly_templates": ("Stop weekly templates", "Stop requested templates and remove matching future events."),
    "replace_weekly_templates": ("Replace weekly templates", "Replace requested templates with a recurring series."),
    "weekly_review": ("Weekly review", "A per-goal summary every week."),
    "remember": ("Remember", "Keep long-term notes about your preferences and plans."),
    "forget": ("Forget", "Remove memory entries that are out of date."),
}
