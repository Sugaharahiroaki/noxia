"use client";

import { useParams, useRouter } from "next/navigation";
import { useState } from "react";
import { useFloor } from "@/components/AppShell";
import { SHIFT_LABEL } from "@/components/ShiftGuard";
import { useToast } from "@/components/Toast";
import { ErrorBox, Field, PageHeader, SaveStatus, Spinner, type SaveState } from "@/components/ui";
import { api, newIdempotencyKey } from "@/lib/api";
import { fmtId } from "@/components/ReportKit";
import { fmtMinutes, fmtTime, yen } from "@/lib/format";
import type { Course, Employee, StoreSettings, Visit } from "@/lib/types";
import { useLoad } from "@/lib/useLoad";

export default function AddCoursePage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const { reload: reloadFloor } = useFloor();
  const toast = useToast();
  const visit = useLoad<Visit>(`/api/visits/${id}`);
  const courses = useLoad<Course[]>("/api/store/courses?active=1");
  const employees = useLoad<Employee[]>("/api/staff/employees?active=1");
  const settings = useLoad<StoreSettings>("/api/store/settings");
  const [label, setLabel] = useState("");
  const [guests, setGuests] = useState(1);
  const [courseId, setCourseId] = useState<number | null>(null);
  const [emp, setEmp] = useState<number | null>(null);
  const [save, setSave] = useState<SaveState>({ kind: "idle" });
  const [idem] = useState(() => newIdempotencyKey());
  const perPerson = settings.data?.price_basis !== "per_group";

  if (visit.loading || courses.loading) return <Spinner />;

  // 合流した人の時間（店舗設定「卓の時間・アラート」）。卓の時間 = いちばん早く始まった、時間のあるセット（サーバーと同じ決まり。決めるのはサーバー）
  const tableMode = settings.data ? settings.data.join_time_mode !== "own" : null;
  // 帰った人のセット（全員が退店・1 人分だけ延長して置いていかれた）は除く（残るセットが無ければ、最初に始まったもの）
  const timed = [...(visit.data?.course_entries ?? [])]
    .filter((e) => e.is_active && !e.is_unlimited && !!e.planned_end_at)
    .sort((a, b) => a.started_at.localeCompare(b.started_at) || a.id - b.id);
  const base = timed.find((e) => !e.timer_off) ?? timed[0];
  const course = courses.data?.find((c) => c.id === courseId) ?? null;
  const timeNote =
    tableMode === null
      ? null
      : !tableMode
        ? "合流した人は、いまの時刻から自分のセットの時間を数えます（卓の人とは別の終了時刻になります）。"
        : !base
          ? "この卓には時間のあるセットが無いので、合流した人はいまの時刻から数えます。"
          : course && course.duration_minutes === null
            ? "時間無制限のセットは、卓の時間に合わせません。"
            : `卓の時間（${fmtTime(base.started_at)}〜${fmtTime(base.planned_end_at as string)}）に合わせます。合流した人も ${fmtTime(base.planned_end_at as string)} に終了です（セット料金は 1 人分そのまま）。`;

  async function submit() {
    if (!courseId) return;
    setSave({ kind: "saving" });
    try {
      await api(`/api/visits/${id}/course-entries`, { method: "POST", idempotencyKey: idem, body: { label, guest_count: guests, course_id: courseId, employee_id: emp } });
      setSave({ kind: "saved" });
      await reloadFloor();
      toast.show({ message: `${visit.data?.table_name ?? ""} に ${guests}名 合流しました` });
      router.replace(`/visits/${id}`);
    } catch (e) {
      setSave({ kind: "error", error: e });
    }
  }

  return (
    <div className="max-w-3xl mx-auto space-y-4">
      <PageHeader title={`伝票 ${fmtId(visit.data?.public_id)} に途中合流・コース追加`} subtitle="あとから同じ卓に入った人・グループのセットを足します。" />
      <ErrorBox error={visit.error || courses.error} />
      <div className="card space-y-3">
        <Field label="対象の名前（任意）">
          <input className="input" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="例: 合流の山本様" />
        </Field>
        <div>
          <span className="label">人数</span>
          <div className="flex items-center gap-2">
            <button className="btn" onClick={() => setGuests(Math.max(1, guests - 1))}>
              −
            </button>
            <span className="text-3xl font-bold num w-12 text-center">{guests}</span>
            <button className="btn" onClick={() => setGuests(guests + 1)}>
              ＋
            </button>
          </div>
        </div>
        <div>
          <span className="label">コース</span>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
            {courses.data?.map((c) => (
              <button key={c.id} className={`btn justify-between ${courseId === c.id ? "btn-primary" : ""}`} onClick={() => setCourseId(c.id)} aria-pressed={courseId === c.id}>
                <span>
                  {c.name} <span className="text-xs opacity-80">{c.duration_minutes ? fmtMinutes(c.duration_minutes) : "無制限"}</span>
                </span>
                <span className="num">
                  {yen(c.price)}
                  {perPerson ? "/人" : "/組"}
                </span>
              </button>
            ))}
          </div>
        </div>
        {timeNote && (
          <p className="rounded-xl px-3 py-2 font-semibold" style={{ background: "var(--color-panel2)", border: "1px solid var(--color-border)" }} data-testid="join-time-note">
            ⏱ {timeNote}
          </p>
        )}
        <Field label="担当（任意）">
          <select className="input" value={emp ?? ""} onChange={(e) => setEmp(e.target.value ? Number(e.target.value) : null)}>
            <option value="">なし</option>
            {employees.data?.map((x) => (
              <option key={x.id} value={x.id}>
                {x.display_name}
                {x.shift_status && x.shift_status !== "working" ? `（${SHIFT_LABEL[x.shift_status]}）` : ""}
              </option>
            ))}
          </select>
        </Field>
        <div className="flex items-center gap-3 justify-end">
          <SaveStatus state={save} />
          <button className="btn" onClick={() => router.back()}>
            戻る
          </button>
          <button className="btn btn-primary btn-lg" onClick={submit} disabled={!courseId || save.kind === "saving"}>
            追加する
          </button>
        </div>
      </div>
    </div>
  );
}
