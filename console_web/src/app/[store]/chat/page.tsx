import type { Metadata } from "next";
import ChatConsole from "@/components/ChatConsole";
import { PageHeader } from "@/components/ui";
import { apiGet } from "@/lib/api";
import type { RuleSet } from "@/lib/types";

export const metadata: Metadata = { title: "Live chat" };

export default async function ChatPage({ params }: PageProps<"/[store]/chat">) {
  const { store } = await params;
  const { rules } = await apiGet<{ rules: RuleSet }>(`/api/t/${store}/chat`);
  const subtitle = rules === "insurance"
    ? "Try the agent the way a lead would. Approval, cover, premiums and payouts go to a licensed person."
    : "Try the agent the way a customer would. Answers come from the store's live orders and its policy.";
  return (
    <div className="p-4 sm:p-6 lg:p-8 max-w-5xl">
      <PageHeader title="Live chat" subtitle={subtitle} />
      <ChatConsole key={store} store={store} rules={rules} />
    </div>
  );
}
