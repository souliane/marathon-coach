# Using the coach

What each page does and how the coach behaves. Setting up the connections is in [setup.md](setup.md), and what happens on the watch is in [watch.md](watch.md).

## Getting started

Until the required steps are done, Today shows a *Get started* list (watch, the coach's AI, runs, first plan, then the optional races and library),
from one place in the server (`setup_status`, also in `GET /api/dashboard`); buttons that need a missing step are
greyed out with a one-line reason. The server also names the one next step (`next_step`, in `/api/setup` and the dashboard):
a weekly plan waiting for your OK ("Your plan for Tue 22 Dec – Mon 28 Dec is waiting for your OK → Review the plan"),
otherwise the first required step not done (the races and the library are optional and never come first). Until the first runs are fetched or a first plan exists, Today hides This week, Your body,
How did it feel and Ask the coach, and empty states point at the next step. Settings → Connections (intervals.icu key, the coach's AI) →
Today → *Fetch latest runs* → Plan → *Get a new plan for the next 7 days* → review warnings → *Approve* → check what the watch gets →
*Send to watch*. Optional, and best done early because the coach uses them: Settings → your races, goals and zones, and Library → upload
plans, lab results, book notes (check the kept facts with Show facts).

## Today

Today shows today's workout (with the coach's check and, if it suggests a change or rest, *Use the coach's change* or
*Keep my planned workout*, or *No thanks* when nothing was planned), the week from Monday to Sunday with done days ticked
("Rest" only on days an approved plan covers, "No plan yet" elsewhere), the races, body signals against your
own average of the last two weeks, how a session felt (an effort from 1 to 10 or a note), your last questions to the
coach and the latest activities. What is planned comes from one place (`coach.planned`): the approved plans replayed
in order, a later plan replacing what an earlier one put on the days it covers, as on the watch; the same pass gives
the days they cover. The daily check is told
today's planned workout from there. Daily checks live on Today; the Plan page lists weekly plans.

## Zones, messages and errors

Workout steps use the zone words very easy, easy, steady, hard and max (`coach.ZONE_WORDS`); when the heart-rate zones in
Settings name one of these words with a range ("easy <143, steady 144-157"), the step shows it ("easy (under 143 bpm)").
Errors say what to do in plain words: every failure shown passes through `errors.plain_error`. Only words written for
the athlete get through ("intervals.icu did not answer. Try again in a few minutes.", "The coach's answer came back garbled.
Try again.", "The coach could not answer just now. Try again in a few minutes.", and a neutral sentence for anything else);
the technical detail goes to the server log. Results show as toasts through one helper (`notify` in `app.js`): a tap closes one, an error closes by
itself after 10 seconds (a long message later) unless hovered or focused, a repeated message is counted, at most two show, and on a phone they
sit under the header. A refusal of what you typed (an empty feedback, an empty upload, no import file) shows under the field.

## Plans

Only the newest pending plan of a kind (weekly, daily) waits for you: storing a new one marks the older ones superseded,
and the Plan page folds them under *Earlier*. On a pending weekly plan you can answer the coach's questions and ask
for a change in words, then press *Send my answers to the coach* (or *Ask for this change*): the coach gets the current plan, your
request, answers and declines, keeps what you did not mention, and the new plan says what was added, removed, moved or changed (start time, distance, steps,
notes, or a new name on the same day).
Approving or declining keeps typed answers too, so the next plan sees them; approving with a change request typed asks first,
because only *Ask for this change* sends it. *Get a new plan* asks before it replaces a plan waiting for your OK.
Every later coach run sees the 20 newest answers and is told not to ask them again.
Each workout has a Keep toggle: approving sends only the kept ones (preview, watch and calendar). Unticked ones are kept
as declined, with an optional reason, and the coach sees them. An unticked day still counts as covered by the plan: an
earlier coach workout on that day and sport is removed, and the preview lists it under *Removed from your watch*.
The Plan page shows the plan waiting for your OK (titled by its week, with a line such as "5 sessions · 55 km running · 1 hard ·
rest Sun, Thu" and one row per day with the workout's start time if it has one, rest days included), then the newest approved plan with a day still to come (so a plan approved today that starts tomorrow is there), then earlier ones folded.
Declining a whole plan asks first. In the send-to-watch preview, a day where one of your own workouts stays next to a new
one is flagged ("Wed 23 Dec will have 2 workouts: …") with *Remove …* and *Keep both*. The app deletes one of your own
workouts only when you press *Remove* for it there: the preview is shown again with it under *Removed from your watch*,
and approving with a removal needs that preview's hash. Only your own workouts on a day the plan writes to can be removed.
intervals.icu does not say which events a delete removed, so after every delete the app reads the watch calendar back
and says in the message if a workout is still there.
Approving a plan (or a daily "rest" or replacement) removes the coach's earlier workouts it replaces, on the watch and in Google Calendar, and says how many.

## Settings

Settings has Your races, You, Connections (with how to get each key and a Connected badge from `setup_status`) and Google
Calendar (optional, folded, with the calendar's default workout start time and calendar-title sharing); the model, athlete ID, time zone and schedule are folded under Advanced.
One Save button, fixed at the bottom of the screen, saves the whole page, and leaving Settings with unsaved edits asks to save or discard them.

## The Watch tab

The Watch tab shows what is on the watch, the backups (with what changed between them) and export and import; approving,
importing and restoring all show the same preview (create, replace, delete, what stays) before anything is written.
A workout may still have to be sent from Garmin Connect to the watch by hand ([how](watch.md)).

## Scheduled and background runs

Daily check 06:30 and weekly plan Monday 06:00 run automatically (times in Settings).
A coach run (proposing, the daily check, a question, answering and proposing again) takes 1 to 3 minutes, longer than a
connection through a proxy stays open. So it runs in the background: a line under the button says what the coach is
doing, that it takes 1 to 3 minutes and that you can leave the page, and the page shows the result when it is
there, also after a reload (`GET /api/jobs` lists the runs going, `GET /api/jobs/{id}` gives one run's state and
result or error). A second click on the same action, for the same plan and with the same text, while it runs joins that run. Anything else
of the same kind is refused with 409 until the first is done: answering a plan while a new plan is being made, different
answers sent from a second tab, or a second question while the coach is still answering the first. A scheduled run is skipped while a run of its kind is going. A dropped connection
while the page waits is retried. Every run that fails, started by you or by the schedule, leaves a notice on Today,
which you can dismiss, so a failure is seen even when no page was open. The notice keeps the kind of run and the cause,
and its sentence is written when shown. A failure of a scheduled run says when the schedule tries again ("It will try again tomorrow at 06:30", worked out from when it failed, and left out once that run is past or when the schedule day cannot be read), and every notice offers the retry that fits: *Fetch now*, *Check again* or *Open Plan*, or *Open Settings* when that needs a missing connection. A later success of the same kind clears it, and a successful fetch clears a
failure that came from fetching from the same source (watch or calendar).

## Open pages update by themselves

What changes elsewhere (the automatic check, a plan approved on another device, a new day) shows on an open page within a
second, without a reload. The page keeps one connection open (`GET /api/events`, server-sent events), which only says
*that* something changed and which coach runs are going. The open tab then reads again what it shows, and is drawn again
only when that is different.

It never draws over what you are doing: with text typed into a plan, a day unticked, unsaved settings or an open dialog,
it waits until you have sent, saved or undone that, and says that something new is there. Saving Settings only
sends the fields you changed. A page in the background closes its
connection and catches up when you come back to it. What you change directly in intervals.icu or Garmin Connect shows when
you open the Watch tab, or come back to it after more than a minute.

## Page files

The page files are sent with `Cache-Control: no-cache`, so the browser checks for a newer copy each time and an old
`app.js` never runs with a newer `index.html`.
