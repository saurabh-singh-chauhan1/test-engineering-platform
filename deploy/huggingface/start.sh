#!/bin/sh
# TESTENG_SPACE_MODE (a Space variable):
#   public  (default): anyone can browse; nothing can be started (no keys exist on a public Space)
#   private: the Space itself is private, so sign-in is off and you can start runs (set GEMINI_API_KEY as a secret)
set -e
if [ "${TESTENG_SPACE_MODE:-public}" = "private" ]; then
  export TESTENG_AUTH=0
else
  export TESTENG_AUTH=1 TESTENG_PUBLIC_VIEWER=1
  unset GEMINI_API_KEY GOOGLE_API_KEY ANTHROPIC_API_KEY
fi
exec testeng api --host 0.0.0.0 --port 7860
