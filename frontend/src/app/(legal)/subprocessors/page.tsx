import type { Metadata } from "next";
import { PageTitle, H2, P, Mail } from "../_ui";

export const metadata: Metadata = {
  title: "Sub-processor Registry | Chatty",
  description: "Official list of sub-processors engaged by PersonaliAI for Chatty in accordance with GDPR Article 28.",
};

interface Subprocessor {
  name: string;
  category: string;
  purpose: string;
  entity: string;
  location: string;
  mechanism: string;
  certifications: string;
}

const SUBPROCESSORS: Subprocessor[] = [
  {
    name: "Supabase Inc.",
    category: "Core Infrastructure",
    purpose: "Primary PostgreSQL database hosting, authentication (JWKS), row-level access control, pgvector embeddings, Realtime, and file storage.",
    entity: "Supabase Inc.",
    location: "United States / AWS Multi-Region (AP / EU / US)",
    mechanism: "EU Standard Contractual Clauses (SCCs)",
    certifications: "SOC 2 Type II, ISO 27001",
  },
  {
    name: "Google Cloud Platform (Cloud Run, Firebase & Vertex AI)",
    category: "Core Infrastructure & AI",
    purpose: "Hosted API compute (Cloud Run), frontend edge hosting (Firebase App Hosting), and Gemini LLM / speech inference under zero-training enterprise terms.",
    entity: "Google Ireland Limited / Google LLC",
    location: "European Union / United States",
    mechanism: "EU-U.S. Data Privacy Framework (DPF) & SCCs",
    certifications: "ISO 27001, SOC 2/3, FedRAMP High",
  },
  {
    name: "Upstash Inc.",
    category: "Core Infrastructure",
    purpose: "Distributed Redis caching and cross-instance API / widget rate limiting.",
    entity: "Upstash Inc.",
    location: "United States / European Union (Region-selectable)",
    mechanism: "Data Processing Agreement with EU SCCs",
    certifications: "SOC 2 Type II",
  },
  {
    name: "LiveKit Inc.",
    category: "Voice Runtime (Opt-In)",
    purpose: "Real-time encrypted WebRTC audio transport, room orchestration, and voice agent session routing when Voice Agent is enabled.",
    entity: "LiveKit Inc.",
    location: "United States / Global Edge Mesh",
    mechanism: "Data Processing Agreement with EU SCCs",
    certifications: "SOC 2 Type II, HIPAA BAA Eligible",
  },
  {
    name: "OpenAI, L.L.C.",
    category: "AI Inference (Opt-In / BYOK)",
    purpose: "Optional LLM completion, Whisper voice transcription, and Realtime audio inference when selected by workspace configuration (zero training API terms).",
    entity: "OpenAI Ireland Ltd. / OpenAI, L.L.C.",
    location: "United States / European Union",
    mechanism: "EU Standard Contractual Clauses (SCCs)",
    certifications: "SOC 2 Type II, ISO 27001",
  },
  {
    name: "Anthropic PBC",
    category: "AI Inference (Opt-In / BYOK)",
    purpose: "Optional Claude LLM reasoning when configured per bot or via BYOK under zero-training commercial API terms.",
    entity: "Anthropic PBC",
    location: "United States",
    mechanism: "Data Processing Agreement with EU SCCs",
    certifications: "SOC 2 Type II, ISO 27001",
  },
  {
    name: "Firecrawl (Mendable AI Inc.)",
    category: "Knowledge Ingestion (Opt-In)",
    purpose: "JavaScript-rendered web page scraping and Markdown extraction when indexing customer-specified public knowledge base URLs.",
    entity: "Mendable AI Inc.",
    location: "United States",
    mechanism: "Data Processing Agreement with EU SCCs",
    certifications: "SOC 2 Type II",
  },
  {
    name: "Jina AI GmbH",
    category: "Knowledge Ingestion (Opt-In)",
    purpose: "Fallback web reader and search grounding for customer-specified public documentation URLs.",
    entity: "Jina AI GmbH",
    location: "European Union (Germany)",
    mechanism: "EU Entity (GDPR Direct Applicability)",
    certifications: "ISO 27001 Aligned",
  },
  {
    name: "Resend Inc.",
    category: "Messaging & Email",
    purpose: "Transactional email delivery, booking confirmation receipts, and two-way inbound support email forwarding.",
    entity: "Resend Inc.",
    location: "United States / EU Relay",
    mechanism: "Data Processing Agreement with EU SCCs",
    certifications: "SOC 2 Type II",
  },
  {
    name: "OneSignal Inc.",
    category: "Messaging & Notifications (Opt-In)",
    purpose: "Optional fallback transactional email notifications and operational alert delivery.",
    entity: "OneSignal Inc.",
    location: "United States",
    mechanism: "EU-U.S. Data Privacy Framework (DPF) & SCCs",
    certifications: "SOC 2 Type II, ISO 27001",
  },
  {
    name: "Meta Platforms Ireland Ltd.",
    category: "Omnichannel (Opt-In)",
    purpose: "Delivery and reception of WhatsApp Business Cloud API messages, Instagram Direct messages, and Facebook Messenger webhooks.",
    entity: "Meta Platforms Ireland Ltd.",
    location: "European Union (Ireland) / United States",
    mechanism: "Meta EU Data Processing Terms & SCCs",
    certifications: "ISO 27001, SOC 2",
  },
  {
    name: "Telegram FZ-LLC",
    category: "Omnichannel (Opt-In)",
    purpose: "Inbound and outbound bot messaging when a workspace connects a Telegram Bot API channel.",
    entity: "Telegram FZ-LLC",
    location: "United Arab Emirates / Global Data Centers",
    mechanism: "Customer-Initiated Channel Integration",
    certifications: "MTProto / TLS Transport Encryption",
  },
  {
    name: "TikTok Technology Limited / TikTok Inc.",
    category: "Omnichannel (Opt-In)",
    purpose: "Inbound and outbound TikTok Business Messaging webhooks when a workspace connects a TikTok Business account.",
    entity: "TikTok Technology Limited (Ireland) / TikTok Inc.",
    location: "European Union (Ireland) / United States",
    mechanism: "TikTok Business Data Processing Terms & SCCs",
    certifications: "ISO 27001",
  },
  {
    name: "Slack Technologies LLC (Salesforce)",
    category: "Omnichannel & Alerts (Opt-In)",
    purpose: "Human escalation alerts, team notifications, and interactive takeover triggers when a workspace connects Slack.",
    entity: "Salesforce / Slack Technologies Limited (Ireland)",
    location: "United States / European Union",
    mechanism: "Salesforce Processor BCRs, DPF & EU SCCs",
    certifications: "SOC 2 Type II, ISO 27001, ISO 27701",
  },
  {
    name: "Twilio Inc.",
    category: "Omnichannel (Opt-In)",
    purpose: "Delivery and inbound reception of Two-Way SMS/MMS messages and TCPA opt-out handling.",
    entity: "Twilio Inc.",
    location: "United States",
    mechanism: "Binding Corporate Rules (BCRs) & EU SCCs",
    certifications: "ISO 27001, SOC 2 Type II",
  },
  {
    name: "Polar Software Inc. & Stripe Inc.",
    category: "Billing & Tax",
    purpose: "Merchant of Record, subscription checkout orchestration, payment processing, and global VAT/sales tax compliance.",
    entity: "Polar Software Inc. / Stripe Inc.",
    location: "United States / European Union",
    mechanism: "EU-U.S. Data Privacy Framework (DPF) & SCCs",
    certifications: "PCI-DSS Level 1, SOC 1 & 2",
  },
  {
    name: "Sentry (Functional Software Inc.)",
    category: "Observability",
    purpose: "Application crash reporting and error diagnostics with automated PII scrubbing prior to event transmission.",
    entity: "Functional Software Inc.",
    location: "United States",
    mechanism: "EU-U.S. Data Privacy Framework (DPF) & SCCs",
    certifications: "SOC 2 Type II, ISO 27001",
  },
];

export default function SubprocessorsPage() {
  return (
    <>
      <PageTitle updated="November 29, 2026">Sub-processor Registry</PageTitle>

      <P>
        Under <strong>Article 28 of the EU General Data Protection Regulation (GDPR)</strong>, PersonaliAI
        maintains an up-to-date registry of third-party sub-processors authorized to process personal data on
        behalf of Chatty Cloud customers. Self-hosted MIT deployments only interact with the external providers
        explicitly configured in their own environment.
      </P>

      <H2>Authorized Third-Party Sub-processors</H2>
      <P>
        All sub-processors undergo technical and security assessments. We require every sub-processor
        to maintain enterprise-grade security standards, encrypt data at rest and in transit, and execute
        appropriate data transfer mechanisms including the European Commission&rsquo;s Standard Contractual Clauses (SCCs)
        or certification under the EU-U.S. Data Privacy Framework (DPF). Sub-processors marked <strong>Opt-In</strong>{" "}
        only receive data when the Controller explicitly enables that channel or integration.
      </P>

      <div className="not-prose my-8 overflow-x-auto rounded-xl border border-zinc-200">
        <table className="min-w-full divide-y divide-zinc-200 text-left text-xs">
          <thead className="bg-zinc-50 font-semibold text-zinc-900">
            <tr>
              <th className="px-4 py-3">Sub-processor</th>
              <th className="px-4 py-3">Category</th>
              <th className="px-4 py-3">Processing Purpose</th>
              <th className="px-4 py-3">Hosting Country</th>
              <th className="px-4 py-3">Transfer Safeguard</th>
              <th className="px-4 py-3">Certifications</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-100 bg-white text-zinc-600">
            {SUBPROCESSORS.map((sub) => (
              <tr key={sub.name} className="hover:bg-zinc-50/50">
                <td className="px-4 py-3.5 font-bold text-zinc-900 whitespace-nowrap">{sub.name}</td>
                <td className="px-4 py-3.5 text-zinc-700 whitespace-nowrap">{sub.category}</td>
                <td className="px-4 py-3.5 leading-relaxed min-w-[240px]">{sub.purpose}</td>
                <td className="px-4 py-3.5 whitespace-nowrap">{sub.location}</td>
                <td className="px-4 py-3.5 text-zinc-700 whitespace-nowrap">{sub.mechanism}</td>
                <td className="px-4 py-3.5 whitespace-nowrap font-mono text-[11px] text-zinc-500">{sub.certifications}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <H2>Zero AI Model Training Commitment</H2>
      <P>
        PersonaliAI strictly mandates that third-party AI model providers (Google Cloud / Vertex AI, OpenAI, and Anthropic)
        do <strong>not</strong> use customer prompts, knowledge documents, or conversational data to train, retrain,
        or fine-tune public foundation models. Customer data is processed solely in transient memory to generate
        real-time responses.
      </P>

      <H2>Sub-processor Change Notifications</H2>
      <P>
        Chatty notifies workspace owners at least 30 days prior to authorizing any new sub-processor that will have
        access to customer personal data. Customers may object to any newly proposed sub-processor on reasonable
        data protection grounds by emailing <Mail user="privacy" />.
      </P>

      <H2>Questions &amp; Legal Inquiries</H2>
      <P>
        For inquiries regarding our sub-processor security evaluations or data protection agreements, contact{" "}
        <Mail user="privacy" />.
      </P>
    </>
  );
}
