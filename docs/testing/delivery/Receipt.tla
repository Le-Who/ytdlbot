----------------------------- MODULE Receipt -----------------------------
EXTENDS Naturals
VARIABLES receipt, attempt, accepted, priorFailure
vars == <<receipt, attempt, accepted, priorFailure>>

Init == receipt = "absent" /\ attempt = "idle" /\ accepted = 0 /\ priorFailure = FALSE
Retryable == receipt \in {"absent", "failed"}

Reserve ==
    /\ Retryable /\ attempt = "idle"
    /\ receipt' = "pending" /\ attempt' = "sending"
    /\ UNCHANGED <<accepted, priorFailure>>

Accept ==
    /\ attempt = "sending" /\ accepted < 2
    /\ attempt' = "received" /\ accepted' = accepted + 1
    /\ UNCHANGED <<receipt, priorFailure>>

Finish(source, result) ==
    /\ receipt = "pending"
    /\ receipt' = IF source = "current" THEN result ELSE receipt
    /\ UNCHANGED accepted

Reject ==
    /\ attempt = "sending"
    /\ Finish("current", "failed") /\ attempt' = "idle"
    /\ priorFailure' = TRUE

LateFailure ==
    /\ priorFailure /\ attempt # "idle"
    /\ Finish("previous", "failed")
    /\ UNCHANGED <<attempt, priorFailure>>

Confirm ==
    /\ attempt = "received"
    /\ Finish("current", "success") /\ attempt' = "idle"
    /\ UNCHANGED priorFailure

Unknown ==
    /\ attempt \in {"sending", "received"}
    /\ Finish("current", "uncertain") /\ attempt' = "idle"
    /\ UNCHANGED priorFailure

Crash ==
    /\ attempt # "idle"
    /\ attempt' = "idle" /\ UNCHANGED <<receipt, accepted, priorFailure>>

RecordFailure ==
    /\ Retryable /\ attempt = "idle"
    /\ receipt' = "failed" /\ UNCHANGED <<attempt, accepted, priorFailure>>

Stop == attempt = "idle" /\ ~Retryable /\ UNCHANGED vars

Next == Reserve \/ Accept \/ Reject \/ Confirm \/ Unknown \/ Crash
        \/ RecordFailure \/ LateFailure \/ Stop

ActiveReserved == attempt # "idle" => receipt = "pending"
AtMostOnce == accepted <= 1
NoUnsafeRetry == accepted > 0 => ~Retryable
NoFalseSuccess == receipt = "success" => accepted = 1
=============================================================================
