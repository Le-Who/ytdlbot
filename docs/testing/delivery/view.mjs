export const title = "One durable Telegram item"
export function state({ receipt, attempt, accepted }) {
  if (receipt === "failed" && attempt !== "idle") return "Active send reopened"
  if (attempt === "sending") return "Send reserved"
  if (attempt === "received") return "Telegram accepted"
  if (receipt === "pending") return "Interrupted send"
  if (receipt === "failed" && accepted) return "Retry after acceptance"
  return { absent: "New", failed: "Retry allowed", success: "Confirmed", uncertain: "Outcome unknown" }[receipt]
}
export function step(action) {
  return {
    Reserve: "reserve before upload",
    Accept: "Telegram accepts",
    LateFailure: "late failure from a previous upload",
    Reject: "definite rejection",
    Confirm: "save receipt",
    Unknown: "cannot confirm",
    Crash: "lose worker",
    RecordFailure: "record known failure",
    Stop: "block replay"
  }[action]
}
