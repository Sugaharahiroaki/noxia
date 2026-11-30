"use client";

import { AttendanceBoard } from "@/components/AttendanceBoard";
import { PageHeader } from "@/components/ui";

/**
 * 出勤・退勤（メニューの「営業」）。出勤か退勤を押すだけの画面で、金額は出さない。
 * お渡し（日払い）・バック集計・支払集計・締め払いは「管理 → 給与・支払い」（/payroll）。
 */
export default function AttendancePage() {
  return (
    <div className="space-y-3">
      <PageHeader title="出勤・退勤" subtitle="自分の名前のところの「出勤」「退勤」を押してください。" />
      <AttendanceBoard />
    </div>
  );
}
