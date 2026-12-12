import { ArrowRight } from "lucide-react";

interface SignInViewProps {
  error: string | null;
  onSignIn: () => void;
}

export function SignInView({ error, onSignIn }: SignInViewProps) {
  return (
    <div className="sunrise-canvas flex min-h-full flex-col items-center justify-center px-4 py-12">
      <div className="w-full max-w-sm rounded-3xl border border-zinc-200/90 bg-white p-8 text-center shadow-[0_20px_50px_-24px_rgba(24,24,27,0.12)]">
        <h1 className="text-xl font-semibold tracking-tight text-zinc-900">
          Sign in to continue
        </h1>
        <p className="mt-2 text-sm leading-relaxed text-zinc-500">
          Access the reports and investigations authorized for your department.
        </p>

        {error && (
          <p
            role="alert"
            className="mt-4 rounded-xl border border-red-200 bg-red-50 px-3.5 py-2.5 text-sm text-red-700"
          >
            {error}
          </p>
        )}

        <button
          type="button"
          onClick={onSignIn}
          className="mt-6 inline-flex w-full items-center justify-center gap-2 rounded-xl bg-[#08679f] px-5 py-2.5 text-sm font-medium text-white shadow-xs transition hover:bg-[#043f77] focus:outline-none focus:ring-2 focus:ring-[#2b96c0]/40 focus:ring-offset-2"
        >
          Sign in
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
