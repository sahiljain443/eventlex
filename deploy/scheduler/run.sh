#!/usr/bin/env bash
# Minimal scheduler for the reference deployment: runs each discovery job on a fixed interval.
# Production deployments should use their own scheduler (cron, Kubernetes CronJob, a state machine)
# and call the same CLI actions. Intervals in seconds, overridable per job.
set -u
PROFILE_EVERY="${EVENTLEX_SCHEDULE_PROFILE_S:-86400}"
REVERIFY_EVERY="${EVENTLEX_SCHEDULE_REVERIFY_S:-86400}"
FEEDBACK_EVERY="${EVENTLEX_SCHEDULE_FEEDBACK_S:-86400}"
CENSUS_EVERY="${EVENTLEX_SCHEDULE_CENSUS_S:-604800}"
now() { date +%s; }
last_profile=0; last_reverify=0; last_feedback=0; last_census=0
echo "scheduler: profile=${PROFILE_EVERY}s reverify=${REVERIFY_EVERY}s feedback=${FEEDBACK_EVERY}s census=${CENSUS_EVERY}s"
while true; do
  t=$(now)
  if (( t - last_census >= CENSUS_EVERY )); then eventlex discovery census --json '{"triggered_by":"scheduled"}' || true; last_census=$t; fi
  if (( t - last_profile >= PROFILE_EVERY )); then eventlex discovery profile --json '{"triggered_by":"scheduled"}' || true; last_profile=$t; fi
  if (( t - last_reverify >= REVERIFY_EVERY )); then eventlex discovery reverify --json '{"triggered_by":"scheduled"}' || true; last_reverify=$t; fi
  if (( t - last_feedback >= FEEDBACK_EVERY )); then eventlex discovery feedback --json '{"triggered_by":"scheduled"}' || true; last_feedback=$t; fi
  sleep 60
done
