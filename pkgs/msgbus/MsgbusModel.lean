/-
  MsgbusModel.lean — Formal state-machine model & machine-checked proofs for
  msgbusd + local push-hint SSE watcher + msgbus wait + agy PreInvocation/Stop hooks.

  Design properties verified (zero `sorry`, zero custom `axiom`, pure Lean 4 core):
    1. Push-hint soundness (`push_hint_soundness`, `quiescent_no_false_negative`):
       Whenever the local SSE watcher is connected and msgbusd emits SSE events
       synchronously in the same turn as each SQLite transition (with watch-daemon
       as the single writer of `dirty/<mailbox>`), no stored unread message can
       ever be missed once the FIFO TCP stream catches up.
    2. Exclusive confirmed delivery (`unique_confirmed_delivery`,
       `wait_and_drain_mutually_exclusive`):
       Atomic `POST /api/drain` (draining only `stored` rows) and two-phase
       `msgbus wait` (`stored -> handedOver -> read`) never both confirm-deliver
       the same message ID.
    3. Crash-recovery liveness (`reaper_unblocks_handed_over`):
       Any message left in `handedOver` after a listener crash can be moved back
       to `stored` by the reaper, dirtying the mailbox again over SSE.
    4. Stop-hook safety & boundedness (`stop_never_fights_cancel`,
       `stop_catches_unread`, `stop_catches_missing_listener`,
       `stop_bounded_rearm`, `stop_allows_healthy_idle`).
-/

namespace Msgbus

abbrev MsgId := Nat
abbrev Mailbox := Nat
abbrev WaiterId := Nat

inductive MsgState where
  | stored
  | handedOver (wid : WaiterId)
  | read
  | acked
  deriving DecidableEq, Repr

structure Msg where
  id : MsgId
  recipient : Mailbox
  state : MsgState
  deriving DecidableEq, Repr

inductive DeliveryKind where
  | waitConfirm (wid : WaiterId)
  | hookDrain
  deriving DecidableEq, Repr

structure Delivery where
  msgId : MsgId
  kind : DeliveryKind
  deriving DecidableEq, Repr

inductive SseEvent where
  | msg (mb : Mailbox)
  | requeued (mb : Mailbox)
  | ack (mb : Mailbox) (remainingStored : Nat)
  | snapshot (dirty : Mailbox → Bool)

def isStored (m : Msg) : Bool :=
  match m.state with
  | .stored => true
  | _ => false

def isStoredFor (mb : Mailbox) (m : Msg) : Bool :=
  (m.recipient == mb) && isStored m

def countStored (msgs : List Msg) (mb : Mailbox) : Nat :=
  (msgs.filter (isStoredFor mb)).length

def hasStored (msgs : List Msg) (mb : Mailbox) : Bool :=
  decide (countStored msgs mb > 0)

def applySse (dirty : Mailbox → Bool) : SseEvent → (Mailbox → Bool)
  | .msg mb => fun x => if x == mb then true else dirty x
  | .requeued mb => fun x => if x == mb then true else dirty x
  | .ack mb rem => fun x => if x == mb then decide (rem > 0) else dirty x
  | .snapshot snap => snap

def replaySse (dirty : Mailbox → Bool) (q : List SseEvent) : Mailbox → Bool :=
  q.foldl applySse dirty

structure SysState where
  nextId : MsgId
  msgs : List Msg
  deliveries : List Delivery
  watcherConnected : Bool
  watcherDirty : Mailbox → Bool
  sseQueue : List SseEvent

def initState : SysState :=
  { nextId := 0
    msgs := []
    deliveries := []
    watcherConnected := false
    watcherDirty := fun _ => false
    sseQueue := [] }

def emitSse (s : SysState) (ev : SseEvent) : List SseEvent :=
  if s.watcherConnected then s.sseQueue ++ [ev] else []

def markWaitFetch (mb : Mailbox) (wid : WaiterId) (m : Msg) : Msg :=
  if m.recipient == mb && isStored m then { m with state := .handedOver wid } else m

def markDrain (mb : Mailbox) (m : Msg) : Msg :=
  if m.recipient == mb && isStored m then { m with state := .read } else m

def markWaitConfirm (mid : MsgId) (wid : WaiterId) (m : Msg) : Msg :=
  if m.id == mid && m.state == .handedOver wid then { m with state := .read } else m

def markReap (mid : MsgId) (m : Msg) : Msg :=
  match m.state with
  | .handedOver _ => if m.id == mid then { m with state := .stored } else m
  | _ => m

def markAck (mid : MsgId) (m : Msg) : Msg :=
  if m.id == mid then
    match m.state with
    | .read => { m with state := .acked }
    | _ => m
  else m

/-- All legal transitions of the msgbusd + local SSE push-watcher protocol. -/
inductive Step : SysState → SysState → Prop where
  /-- `POST /api/send`: insert `stored` row and emit SSE `message` synchronously. -/
  | send (s : SysState) (mb : Mailbox) :
      Step s
        { s with
          nextId := s.nextId + 1
          msgs := s.msgs ++ [{ id := s.nextId, recipient := mb, state := .stored }]
          sseQueue := emitSse s (.msg mb) }

  /-- `GET /api/wait`: atomically move `stored` rows for `mb` to `handedOver wid`. -/
  | waitFetch (s : SysState) (mb : Mailbox) (wid : WaiterId) :
      Step s { s with msgs := s.msgs.map (markWaitFetch mb wid) }

  /-- `POST /api/ack` from `msgbus wait`: move a `handedOver wid` row to `read`,
      record confirmed delivery, and emit SSE `ack` with exact remaining `stored` count. -/
  | waitConfirm (s : SysState) (mid : MsgId) (mb : Mailbox) (wid : WaiterId)
      (hMem : ({ id := mid, recipient := mb, state := .handedOver wid } : Msg) ∈ s.msgs) :
      Step s
        { s with
          msgs := s.msgs.map (markWaitConfirm mid wid)
          deliveries := { msgId := mid, kind := .waitConfirm wid } :: s.deliveries
          sseQueue := emitSse s (.ack mb (countStored (s.msgs.map (markWaitConfirm mid wid)) mb)) }

  /-- `POST /api/drain` from `PreInvocation`/`Stop`: atomically drain ONLY `stored`
      rows for `mb` to `read`, record deliveries, and emit SSE `ack(mb, 0)`.
      Critically, hooks NEVER mutate `watcherDirty` directly (watch-daemon is the
      single writer), eliminating the TOCTOU clear-after-concurrent-send race. -/
  | hookDrain (s : SysState) (mb : Mailbox) :
      Step s
        { s with
          msgs := s.msgs.map (markDrain mb)
          deliveries :=
            ((s.msgs.filter (isStoredFor mb)).map (fun m => { msgId := m.id, kind := .hookDrain }))
              ++ s.deliveries
          sseQueue := emitSse s (.ack mb (countStored (s.msgs.map (markDrain mb)) mb)) }

  /-- Background reaper: a `handedOver` message whose listener crashed reverts to
      `stored` and emits SSE `requeued`. -/
  | reapHandedOver (s : SysState) (mid : MsgId) (mb : Mailbox) (wid : WaiterId)
      (hMem : ({ id := mid, recipient := mb, state := .handedOver wid } : Msg) ∈ s.msgs) :
      Step s
        { s with
          msgs := s.msgs.map (markReap mid)
          sseQueue := emitSse s (.requeued mb) }

  /-- Explicit user/UI `ack` of an already-read message (`read -> acked`). -/
  | ackRead (s : SysState) (mid : MsgId) (mb : Mailbox) :
      Step s
        { s with
          msgs := s.msgs.map (markAck mid)
          sseQueue := emitSse s (.ack mb (countStored (s.msgs.map (markAck mid)) mb)) }

  /-- Local `watch-daemon` consumes the next FIFO SSE event from the TCP stream. -/
  | watcherRecv (s : SysState) (ev : SseEvent) (rest : List SseEvent)
      (hConn : s.watcherConnected = true)
      (hQ : s.sseQueue = ev :: rest) :
      Step s
        { s with
          watcherDirty := applySse s.watcherDirty ev
          sseQueue := rest }

  /-- Local `watch-daemon` detects disconnect/timeout and clears `healthy`. -/
  | watcherDisconnect (s : SysState) :
      Step s
        { s with
          watcherConnected := false
          sseQueue := [] }

  /-- Local `watch-daemon` connects/reconnects and receives exact `unread_snapshot`. -/
  | watcherReconnect (s : SysState) :
      Step s
        { s with
          watcherConnected := true
          sseQueue := [.snapshot (hasStored s.msgs)] }

inductive Reachable : SysState → Prop where
  | init : Reachable initState
  | step {s s' : SysState} : Reachable s → Step s s' → Reachable s'

/-! ### Helper theorems -/

theorem replaySse_snoc (d : Mailbox → Bool) (q : List SseEvent) (ev : SseEvent) (x : Mailbox) :
    replaySse d (q ++ [ev]) x = applySse (replaySse d q) ev x := by
  simp [replaySse, List.foldl_append]

theorem hasStored_iff_exists (msgs : List Msg) (mb : Mailbox) :
    hasStored msgs mb = true ↔ ∃ m ∈ msgs, isStoredFor mb m = true := by
  simp [hasStored, countStored, List.length_pos_iff_exists_mem, List.mem_filter]

theorem countStored_mono_filter_imp {msgs : List Msg} {f : Msg → Msg} {mb : Mailbox}
    (h : ∀ m ∈ msgs, isStoredFor mb (f m) = true → isStoredFor mb m = true) :
    hasStored (msgs.map f) mb = true → hasStored msgs mb = true := by
  intro hs
  rw [hasStored_iff_exists] at hs ⊢
  rcases hs with ⟨m', hm', hsf⟩
  rw [List.mem_map] at hm'
  rcases hm' with ⟨m, hm, rfl⟩
  exact ⟨m, hm, h m hm hsf⟩

theorem countStored_eq_of_iff {msgs : List Msg} {f : Msg → Msg} {mb : Mailbox}
    (h : ∀ m ∈ msgs, isStoredFor mb (f m) = isStoredFor mb m) :
    hasStored (msgs.map f) mb = hasStored msgs mb := by
  cases hL : hasStored (msgs.map f) mb <;> cases hR : hasStored msgs mb
  · rfl
  · exfalso
    rw [hasStored_iff_exists] at hR
    rcases hR with ⟨m, hm, hsf⟩
    have : hasStored (msgs.map f) mb = true := by
      rw [hasStored_iff_exists]
      exact ⟨f m, List.mem_map_of_mem hm, by rw [h m hm]; exact hsf⟩
    rw [this] at hL
    cases hL
  · exfalso
    rw [hasStored_iff_exists] at hL
    rcases hL with ⟨m', hm', hsf⟩
    rw [List.mem_map] at hm'
    rcases hm' with ⟨m, hm, rfl⟩
    have : hasStored msgs mb = true := by
      rw [hasStored_iff_exists]
      exact ⟨m, hm, by rw [← h m hm]; exact hsf⟩
    rw [this] at hR
    cases hR
  · rfl

/-! ### Invariants -/

def PushHintSound (s : SysState) : Prop :=
  s.watcherConnected = true →
    ∀ mb, hasStored s.msgs mb = true → replaySse s.watcherDirty s.sseQueue mb = true

def IdsBounded (s : SysState) : Prop :=
  ∀ m ∈ s.msgs, m.id < s.nextId

def UniqueIds (s : SysState) : Prop :=
  (s.msgs.map Msg.id).Nodup

/-- Every confirmed delivery corresponds to a message currently in `read` or `acked`. -/
def DeliveriesAreRead (s : SysState) : Prop :=
  ∀ d ∈ s.deliveries, ∃ m ∈ s.msgs, m.id = d.msgId ∧ (m.state = .read ∨ m.state = .acked)

/-- No message ID ever appears twice in the confirmed delivery log. -/
def DeliveriesUnique (s : SysState) : Prop :=
  (s.deliveries.map Delivery.msgId).Nodup

structure Invariant (s : SysState) : Prop where
  pushSound : PushHintSound s
  idsBounded : IdsBounded s
  uniqueIds : UniqueIds s
  delivRead : DeliveriesAreRead s
  delivUnique : DeliveriesUnique s

theorem markWaitFetch_stored_imp (mb : Mailbox) (wid : WaiterId) (x : Mailbox) (m : Msg) :
    isStoredFor x (markWaitFetch mb wid m) = true → isStoredFor x m = true := by
  unfold markWaitFetch isStoredFor isStored
  by_cases h : (m.recipient == mb && match m.state with | .stored => true | _ => false) = true
  · simp [h]
  · simp [h]

theorem markWaitConfirm_stored_eq (mid : MsgId) (wid : WaiterId) (x : Mailbox) (m : Msg) :
    isStoredFor x (markWaitConfirm mid wid m) = isStoredFor x m := by
  unfold markWaitConfirm isStoredFor isStored
  by_cases h : (m.id == mid && m.state == .handedOver wid) = true
  · simp only [h, ↓reduceIte]
    have hs : m.state = .handedOver wid := by
      simp only [Bool.and_eq_true, beq_iff_eq] at h
      exact h.2
    simp [hs]
  · simp [h]

theorem markDrain_stored_other (mb x : Mailbox) (hNe : x ≠ mb) (m : Msg) :
    isStoredFor x (markDrain mb m) = isStoredFor x m := by
  unfold markDrain isStoredFor isStored
  by_cases hr : (m.recipient == mb) = true
  · have hrm : m.recipient = mb := beq_iff_eq.mp hr
    have hrx : (m.recipient == x) = false := by
      rw [hrm]; exact beq_false_of_ne (Ne.symm hNe)
    cases hm : m.state <;> simp [hr, hrx, hm]
  · simp [hr]

theorem markReap_stored_other (mid : MsgId) (mb x : Mailbox) (hNe : x ≠ mb)
    (m : Msg) (hRec : m.id = mid → m.recipient = mb) :
    isStoredFor x (markReap mid m) = isStoredFor x m := by
  unfold markReap isStoredFor isStored
  cases hm : m.state with
  | handedOver wid =>
    by_cases hi : (m.id == mid) = true
    · have hid : m.id = mid := beq_iff_eq.mp hi
      have hrm : m.recipient = mb := hRec hid
      have hrx : (m.recipient == x) = false := by
        rw [hrm]; exact beq_false_of_ne (Ne.symm hNe)
      simp [hi, hrx]
    · simp [hi, hm]
  | stored => simp [hm]
  | read => simp [hm]
  | acked => simp [hm]

theorem markAck_stored_eq (mid : MsgId) (x : Mailbox) (m : Msg) :
    isStoredFor x (markAck mid m) = isStoredFor x m := by
  unfold markAck isStoredFor isStored
  by_cases hi : (m.id == mid) = true
  · cases hm : m.state <;> simp [hi, hm]
  · simp [hi]

theorem unique_id_eq_recipient {msgs : List Msg} (hUniq : (msgs.map Msg.id).Nodup)
    {m₁ m₂ : Msg} (h₁ : m₁ ∈ msgs) (h₂ : m₂ ∈ msgs) (hId : m₁.id = m₂.id) :
    m₁ = m₂ := by
  induction msgs with
  | nil => cases h₁
  | cons a rest ih =>
    simp only [List.map_cons, List.nodup_cons, List.mem_map] at hUniq
    rcases hUniq with ⟨hNotIn, hRest⟩
    simp only [List.mem_cons] at h₁ h₂
    rcases h₁ with rfl | h₁ <;> rcases h₂ with rfl | h₂
    · rfl
    · exfalso; exact hNotIn ⟨m₂, h₂, hId.symm⟩
    · exfalso; exact hNotIn ⟨m₁, h₁, hId⟩
    · exact ih hRest h₁ h₂

theorem id_preserved_waitFetch (mb : Mailbox) (wid : WaiterId) (m : Msg) :
    (markWaitFetch mb wid m).id = m.id := by
  unfold markWaitFetch; split <;> rfl

theorem id_preserved_waitConfirm (mid : MsgId) (wid : WaiterId) (m : Msg) :
    (markWaitConfirm mid wid m).id = m.id := by
  unfold markWaitConfirm; split <;> rfl

theorem id_preserved_drain (mb : Mailbox) (m : Msg) :
    (markDrain mb m).id = m.id := by
  unfold markDrain; split <;> rfl

theorem id_preserved_reap (mid : MsgId) (m : Msg) :
    (markReap mid m).id = m.id := by
  unfold markReap
  cases m.state with
  | handedOver _ => simp only; split <;> rfl
  | stored => rfl
  | read => rfl
  | acked => rfl

theorem id_preserved_ack (mid : MsgId) (m : Msg) :
    (markAck mid m).id = m.id := by
  unfold markAck; split
  · cases m.state <;> rfl
  · rfl

theorem map_id_preserved {msgs : List Msg} {f : Msg → Msg} (hf : ∀ m, (f m).id = m.id) :
    (msgs.map f).map Msg.id = msgs.map Msg.id := by
  rw [List.map_map]
  apply List.map_congr_left
  intro m _
  exact hf m

theorem delivRead_preserved_by_map {msgs : List Msg} {delivs : List Delivery} {f : Msg → Msg}
    (hDR : ∀ d ∈ delivs, ∃ m ∈ msgs, m.id = d.msgId ∧ (m.state = .read ∨ m.state = .acked))
    (hId : ∀ m, (f m).id = m.id)
    (hSt : ∀ m, (m.state = .read ∨ m.state = .acked) → ((f m).state = .read ∨ (f m).state = .acked)) :
    ∀ d ∈ delivs, ∃ m ∈ msgs.map f, m.id = d.msgId ∧ (m.state = .read ∨ m.state = .acked) := by
  intro d hd
  rcases hDR d hd with ⟨m, hm, hid, hst⟩
  exact ⟨f m, List.mem_map_of_mem hm, by rw [hId m]; exact hid, hSt m hst⟩

theorem nodup_filter_map_id {msgs : List Msg} {p : Msg → Bool}
    (hUniq : (msgs.map Msg.id).Nodup) :
    ((msgs.filter p).map Msg.id).Nodup := by
  induction msgs with
  | nil => simp
  | cons a rest ih =>
    simp only [List.map_cons, List.nodup_cons, List.mem_map] at hUniq
    rcases hUniq with ⟨hNotIn, hRest⟩
    simp only [List.filter_cons]
    split
    · simp only [List.map_cons, List.nodup_cons, List.mem_map]
      refine ⟨?_, ih hRest⟩
      rintro ⟨m, hm, hid⟩
      exact hNotIn ⟨m, (List.mem_filter.mp hm).1, hid⟩
    · exact ih hRest

theorem invariant_init : Invariant initState := by
  refine ⟨?_, ?_, ?_, ?_, ?_⟩
  · intro h; simp [initState] at h
  · intro m hm; simp [initState] at hm
  · simp [UniqueIds, initState]
  · intro d hd; simp [initState] at hd
  · simp [DeliveriesUnique, initState]

theorem invariant_step {s s' : SysState} (hInv : Invariant s) (hStep : Step s s') :
    Invariant s' := by
  cases hStep with
  | send mb =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      dsimp only at hConn hx ⊢
      simp only [emitSse, hConn, ↓reduceIte]
      rw [replaySse_snoc]
      by_cases hxm : x = mb
      · subst hxm; simp [applySse]
      · have hne : (x == mb) = false := beq_false_of_ne hxm
        simp only [applySse, hne]
        rw [hasStored_iff_exists] at hx
        rcases hx with ⟨m, hm, hsf⟩
        rw [List.mem_append, List.mem_singleton] at hm
        rcases hm with hm | rfl
        · exact hInv.pushSound hConn x ((hasStored_iff_exists s.msgs x).mpr ⟨m, hm, hsf⟩)
        · exfalso
          simp only [isStoredFor, Bool.and_eq_true, beq_iff_eq] at hsf
          exact hxm hsf.1.symm
    · intro m hm
      rw [List.mem_append, List.mem_singleton] at hm
      rcases hm with hm | rfl
      · exact Nat.lt_succ_of_lt (hInv.idsBounded m hm)
      · exact Nat.lt_succ_self s.nextId
    · unfold UniqueIds
      simp only [List.map_append, List.map_cons, List.map_nil]
      rw [List.nodup_append]
      refine ⟨hInv.uniqueIds, by simp, ?_⟩
      intro a ha b hb heq
      rw [List.mem_map] at ha
      rw [List.mem_singleton] at hb
      rcases ha with ⟨m, hm, rfl⟩
      subst hb
      exact Nat.ne_of_lt (hInv.idsBounded m hm) heq
    · intro d hd
      rcases hInv.delivRead d hd with ⟨m, hm, hid, hst⟩
      exact ⟨m, List.mem_append_left _ hm, hid, hst⟩
    · exact hInv.delivUnique

  | waitFetch mb wid =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      have hxOld : hasStored s.msgs x = true :=
        countStored_mono_filter_imp (fun m _ => markWaitFetch_stored_imp mb wid x m) hx
      exact hInv.pushSound hConn x hxOld
    · intro m' hm'
      rw [List.mem_map] at hm'
      rcases hm' with ⟨m, hm, rfl⟩
      rw [id_preserved_waitFetch]
      exact hInv.idsBounded m hm
    · unfold UniqueIds
      rw [map_id_preserved (id_preserved_waitFetch mb wid)]
      exact hInv.uniqueIds
    · exact delivRead_preserved_by_map hInv.delivRead (id_preserved_waitFetch mb wid) (fun m hst => by
        unfold markWaitFetch isStored
        rcases hst with h | h <;> simp [h])
    · exact hInv.delivUnique

  | waitConfirm mid mb wid hMem =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      dsimp only at hConn hx ⊢
      simp only [emitSse, hConn, ↓reduceIte]
      rw [replaySse_snoc]
      by_cases hxm : x = mb
      · subst hxm
        simpa [applySse, hasStored] using hx
      · have hne : (x == mb) = false := beq_false_of_ne hxm
        simp only [applySse, hne]
        have hEq := countStored_eq_of_iff (msgs := s.msgs) (f := markWaitConfirm mid wid) (mb := x)
          (fun m _ => markWaitConfirm_stored_eq mid wid x m)
        rw [hEq] at hx
        exact hInv.pushSound hConn x hx
    · intro m' hm'
      rw [List.mem_map] at hm'
      rcases hm' with ⟨m, hm, rfl⟩
      rw [id_preserved_waitConfirm]
      exact hInv.idsBounded m hm
    · unfold UniqueIds
      rw [map_id_preserved (id_preserved_waitConfirm mid wid)]
      exact hInv.uniqueIds
    · intro d hd
      simp only [List.mem_cons] at hd
      rcases hd with rfl | hd
      · refine ⟨markWaitConfirm mid wid { id := mid, recipient := mb, state := .handedOver wid },
          List.mem_map_of_mem hMem, ?_, ?_⟩
        · simp [markWaitConfirm]
        · left; simp [markWaitConfirm]
      · exact delivRead_preserved_by_map hInv.delivRead (id_preserved_waitConfirm mid wid) (fun m hst => by
          unfold markWaitConfirm
          rcases hst with h | h <;> simp [h]) d hd
    · unfold DeliveriesUnique
      simp only [List.map_cons, List.nodup_cons, List.mem_map]
      refine ⟨?_, hInv.delivUnique⟩
      rintro ⟨d, hd, hId⟩
      rcases hInv.delivRead d hd with ⟨m, hm, hmid, hst⟩
      have hEqM : m = { id := mid, recipient := mb, state := .handedOver wid } :=
        unique_id_eq_recipient hInv.uniqueIds hm hMem (hmid.trans hId)
      rw [hEqM] at hst
      rcases hst with h | h <;> cases h

  | hookDrain mb =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      dsimp only at hConn hx ⊢
      simp only [emitSse, hConn, ↓reduceIte]
      rw [replaySse_snoc]
      by_cases hxm : x = mb
      · subst hxm
        simpa [applySse, hasStored] using hx
      · have hne : (x == mb) = false := beq_false_of_ne hxm
        simp only [applySse, hne]
        have hEq := countStored_eq_of_iff (msgs := s.msgs) (f := markDrain mb) (mb := x)
          (fun m _ => markDrain_stored_other mb x hxm m)
        rw [hEq] at hx
        exact hInv.pushSound hConn x hx
    · intro m' hm'
      rw [List.mem_map] at hm'
      rcases hm' with ⟨m, hm, rfl⟩
      rw [id_preserved_drain]
      exact hInv.idsBounded m hm
    · unfold UniqueIds
      rw [map_id_preserved (id_preserved_drain mb)]
      exact hInv.uniqueIds
    · intro d hd
      rw [List.mem_append] at hd
      rcases hd with hd | hd
      · rw [List.mem_map] at hd
        rcases hd with ⟨m, hm, rfl⟩
        rw [List.mem_filter] at hm
        rcases hm with ⟨hmIn, hsf⟩
        refine ⟨markDrain mb m, List.mem_map_of_mem hmIn, id_preserved_drain mb m, ?_⟩
        left
        simp only [isStoredFor, Bool.and_eq_true] at hsf
        simp [markDrain, hsf.1, hsf.2]
      · exact delivRead_preserved_by_map hInv.delivRead (id_preserved_drain mb) (fun m hst => by
          unfold markDrain isStored
          rcases hst with h | h <;> simp [h]) d hd
    · unfold DeliveriesUnique
      rw [List.map_append, List.nodup_append]
      have hNewMap :
          ((s.msgs.filter (isStoredFor mb)).map (fun m => { msgId := m.id, kind := DeliveryKind.hookDrain })).map
              Delivery.msgId =
            (s.msgs.filter (isStoredFor mb)).map Msg.id := by
        simp [List.map_map]
      refine ⟨by rw [hNewMap]; exact nodup_filter_map_id hInv.uniqueIds, hInv.delivUnique, ?_⟩
      intro a ha b hb heq
      rw [hNewMap, List.mem_map] at ha
      rw [List.mem_map] at hb
      rcases ha with ⟨m₁, hm₁, rfl⟩
      rcases hb with ⟨d, hd, rfl⟩
      rw [List.mem_filter] at hm₁
      rcases hm₁ with ⟨hm₁In, hsf₁⟩
      rcases hInv.delivRead d hd with ⟨m₂, hm₂In, hm₂Id, hst₂⟩
      have hEqM : m₁ = m₂ :=
        unique_id_eq_recipient hInv.uniqueIds hm₁In hm₂In (heq.trans hm₂Id.symm)
      subst hEqM
      simp only [isStoredFor, isStored, Bool.and_eq_true] at hsf₁
      rcases hst₂ with h | h <;> simp [h] at hsf₁

  | reapHandedOver mid mb wid hMem =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      dsimp only at hConn hx ⊢
      simp only [emitSse, hConn, ↓reduceIte]
      rw [replaySse_snoc]
      by_cases hxm : x = mb
      · subst hxm; simp [applySse]
      · have hne : (x == mb) = false := beq_false_of_ne hxm
        simp only [applySse, hne]
        have hEq := countStored_eq_of_iff (msgs := s.msgs) (f := markReap mid) (mb := x)
          (fun m hm => markReap_stored_other mid mb x hxm m (fun hid => by
            have hEqM := unique_id_eq_recipient hInv.uniqueIds hm hMem hid
            exact congrArg Msg.recipient hEqM))
        rw [hEq] at hx
        exact hInv.pushSound hConn x hx
    · intro m' hm'
      rw [List.mem_map] at hm'
      rcases hm' with ⟨m, hm, rfl⟩
      rw [id_preserved_reap]
      exact hInv.idsBounded m hm
    · unfold UniqueIds
      rw [map_id_preserved (id_preserved_reap mid)]
      exact hInv.uniqueIds
    · exact delivRead_preserved_by_map hInv.delivRead (id_preserved_reap mid) (fun m hst => by
        unfold markReap
        rcases hst with h | h <;> simp [h])
    · exact hInv.delivUnique

  | ackRead mid mb =>
    refine ⟨?_, ?_, ?_, ?_, ?_⟩
    · intro hConn x hx
      dsimp only at hConn hx ⊢
      simp only [emitSse, hConn, ↓reduceIte]
      rw [replaySse_snoc]
      by_cases hxm : x = mb
      · subst hxm
        simpa [applySse, hasStored] using hx
      · have hne : (x == mb) = false := beq_false_of_ne hxm
        simp only [applySse, hne]
        have hEq := countStored_eq_of_iff (msgs := s.msgs) (f := markAck mid) (mb := x)
          (fun m _ => markAck_stored_eq mid x m)
        rw [hEq] at hx
        exact hInv.pushSound hConn x hx
    · intro m' hm'
      rw [List.mem_map] at hm'
      rcases hm' with ⟨m, hm, rfl⟩
      rw [id_preserved_ack]
      exact hInv.idsBounded m hm
    · unfold UniqueIds
      rw [map_id_preserved (id_preserved_ack mid)]
      exact hInv.uniqueIds
    · exact delivRead_preserved_by_map hInv.delivRead (id_preserved_ack mid) (fun m hst => by
        unfold markAck
        split
        · rcases hst with h | h <;> simp [h]
        · exact hst)
    · exact hInv.delivUnique

  | watcherRecv ev rest hConn hQ =>
    refine ⟨?_, hInv.idsBounded, hInv.uniqueIds, hInv.delivRead, hInv.delivUnique⟩
    intro _ x hx
    have h := hInv.pushSound hConn x hx
    rw [hQ] at h
    exact h

  | watcherDisconnect =>
    refine ⟨?_, hInv.idsBounded, hInv.uniqueIds, hInv.delivRead, hInv.delivUnique⟩
    intro hConn
    cases hConn

  | watcherReconnect =>
    refine ⟨?_, hInv.idsBounded, hInv.uniqueIds, hInv.delivRead, hInv.delivUnique⟩
    intro _ x hx
    simp [replaySse, applySse, hx]

theorem reachable_invariant {s : SysState} (h : Reachable s) : Invariant s := by
  induction h with
  | init => exact invariant_init
  | step _ hStep ih => exact invariant_step ih hStep

/-! ### Main Safety & Liveness Theorems -/

/-- Theorem 1: Push-hint soundness across the in-flight FIFO SSE stream. -/
theorem push_hint_soundness {s : SysState} (h : Reachable s)
    (hConn : s.watcherConnected = true) (mb : Mailbox)
    (hStored : hasStored s.msgs mb = true) :
    replaySse s.watcherDirty s.sseQueue mb = true :=
  (reachable_invariant h).pushSound hConn mb hStored

/-- Corollary 1a: Once the TCP stream is caught up (`sseQueue = []`), no unread
    `stored` message can EVER be hidden by a clean local dirty flag. -/
theorem quiescent_no_false_negative {s : SysState} (h : Reachable s)
    (hConn : s.watcherConnected = true) (hQ : s.sseQueue = []) (mb : Mailbox)
    (hStored : hasStored s.msgs mb = true) :
    s.watcherDirty mb = true := by
  have hs := push_hint_soundness h hConn mb hStored
  simpa [replaySse, hQ] using hs

/-- Theorem 2: No message ID is ever confirmed-delivered twice. -/
theorem unique_confirmed_delivery {s : SysState} (h : Reachable s) :
    (s.deliveries.map Delivery.msgId).Nodup :=
  (reachable_invariant h).delivUnique

/-- Corollary 2a: `msgbus wait` confirmation and `PreInvocation`/`Stop` `hookDrain`
    are strictly mutually exclusive for every message ID (no double-delivery). -/
theorem wait_and_drain_mutually_exclusive {s : SysState} (h : Reachable s)
    (mid : MsgId) (wid : WaiterId) :
    ¬ ({ msgId := mid, kind := .waitConfirm wid } ∈ s.deliveries ∧
       { msgId := mid, kind := .hookDrain } ∈ s.deliveries) := by
  rintro ⟨hW, hD⟩
  have hNd := unique_confirmed_delivery h
  have hDiff : ({ msgId := mid, kind := .waitConfirm wid } : Delivery) ≠
      { msgId := mid, kind := .hookDrain } := by
    intro heq
    cases heq
  have hAux : ∀ {l : List Delivery} {a b : Delivery},
      (l.map Delivery.msgId).Nodup → a ∈ l → b ∈ l → a.msgId = b.msgId → a = b := by
    intro l
    induction l with
    | nil => intro _ _ _ hMem; cases hMem
    | cons x xs ih =>
      intro a b hN ha hb hEq
      simp only [List.map_cons, List.nodup_cons, List.mem_map] at hN
      rcases hN with ⟨hNotIn, hRest⟩
      simp only [List.mem_cons] at ha hb
      rcases ha with rfl | ha <;> rcases hb with rfl | hb
      · rfl
      · exfalso; exact hNotIn ⟨b, hb, hEq.symm⟩
      · exfalso; exact hNotIn ⟨a, ha, hEq⟩
      · exact ih hRest ha hb hEq
  exact hDiff (hAux hNd hW hD rfl)

/-- Theorem 3: Crash-recovery liveness — any message stranded in `handedOver` can
    step via `reapHandedOver` back to `stored` with `hasStored = true` and a
    matching SSE `requeued` event keeping push-hint soundness intact. -/
theorem reaper_unblocks_handed_over {s : SysState} (h : Reachable s)
    (mid : MsgId) (mb : Mailbox) (wid : WaiterId)
    (hStranded : ({ id := mid, recipient := mb, state := .handedOver wid } : Msg) ∈ s.msgs) :
    ∃ s', Step s s' ∧ Reachable s' ∧ hasStored s'.msgs mb = true := by
  have hStep : Step s
      { s with
        msgs := s.msgs.map (markReap mid)
        sseQueue := emitSse s (.requeued mb) } :=
    Step.reapHandedOver s mid mb wid hStranded
  refine ⟨_, hStep, Reachable.step h hStep, ?_⟩
  rw [hasStored_iff_exists]
  refine ⟨markReap mid { id := mid, recipient := mb, state := .handedOver wid },
    List.mem_map_of_mem hStranded, ?_⟩
  simp [markReap, isStoredFor, isStored]

/-! ### Theorem 4: Antigravity `Stop` Hook Safety, Liveness & Boundedness -/

inductive TermReason where
  | noToolCall
  | userCanceled
  | error
  | other
  deriving DecidableEq, Repr

inductive StopDecision where
  | allowStop
  | continueWithUnread
  | continueArmListener
  deriving DecidableEq, Repr

def stopHookDecision (reason : TermReason) (hasUnread listenerAlive continuationActive : Bool) :
    StopDecision :=
  if reason != .noToolCall then .allowStop
  else if hasUnread then .continueWithUnread
  else if !listenerAlive && !continuationActive then .continueArmListener
  else .allowStop

theorem stop_never_fights_cancel (r : TermReason) (hr : r ≠ .noToolCall)
    (u l c : Bool) : stopHookDecision r u l c = .allowStop := by
  unfold stopHookDecision
  have : (r != .noToolCall) = true := bne_iff_ne.mpr hr
  simp [this]

theorem stop_catches_unread (l c : Bool) :
    stopHookDecision .noToolCall true l c = .continueWithUnread := by
  rfl

theorem stop_catches_missing_listener :
    stopHookDecision .noToolCall false false false = .continueArmListener := by
  rfl

theorem stop_bounded_rearm (l : Bool) :
    stopHookDecision .noToolCall false l true = .allowStop := by
  cases l <;> rfl

theorem stop_allows_healthy_idle (c : Bool) :
    stopHookDecision .noToolCall false true c = .allowStop := by
  cases c <;> rfl

end Msgbus
