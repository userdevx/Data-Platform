import { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { ALL_SECTIONS, SECTIONS, type DataSection } from "../config/dataSections";
import DataClearingForm from "./DataClearingForm";
import "./ManageDataPage.css";

type Props = {
  accountId: string | null;
  accountStatus: string;
  onLogin: () => void;
  onBack: () => void;
};

export default function ManageDataPage({
  accountId,
  accountStatus,
  onLogin,
  onBack
}: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [verifiedId, setVerifiedId] = useState<string | null>(null);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState<DataSection[]>([]);
  const [range, setRange] = useState("all");

  const [clearingBusy, setClearingBusy] =
    useState(false);

  useEffect(() => {
    const element = dialog.current;
    if (element && !element.open) element.showModal();

    return () => {
      if (element?.open) element.close();
    };
  }, []);

  useEffect(() => {
    let cancelled = false;

    setVerifiedId(null);
    setError("");
    setSelected([]);
    setRange("all");

    if (accountStatus !== "signed-in" || !accountId) {
      return;
    }

    invoke<string>("data_management_account")
      .then((id) => {
        if (cancelled) return;
        if (id !== accountId) {
          setError("Account verification failed.");
          return;
        }
        setVerifiedId(id);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(String(reason));
      });

    return () => { cancelled = true; };
  }, [accountId, accountStatus]);

  const authorized =
    accountStatus === "signed-in" &&
    accountId !== null &&
    verifiedId === accountId &&
    !error;

  const checking =
    accountStatus === "checking" ||
    (accountStatus === "signed-in" &&
      accountId !== null && !verifiedId && !error);

  function toggle(section: DataSection) {
    setSelected((current) =>
      ALL_SECTIONS.filter((item) =>
        item === section ? !current.includes(item) : current.includes(item)
      )
    );
  }

  return (
    <dialog
      ref={dialog}
      className="dw-manage-dialog"
      aria-labelledby="dw-manage-title"
      onCancel={(event) => {
        event.preventDefault();

        if (!clearingBusy) {
          onBack();
        }
      }}
    >
      <header className="dw-manage-header">
        <h1 id="dw-manage-title">Manage Data</h1>
        <button
          className="dw-manage-close"
          onClick={onBack}
          aria-label="Close"
          disabled={clearingBusy}
        >
          ×
        </button>
      </header>

      {!authorized ? (
        <section className="dw-manage-login">
          {checking ? (
            <p role="status">Checking account...</p>
          ) : (
            <>
              <button
                className="dw-manage-primary"
                onClick={onLogin}
              >
                Login
              </button>
              <p>
                Access, manage and clear information
                associated with your account.
              </p>
            </>
          )}
          {error && <p role="alert">{error}</p>}
        </section>
      ) : (
        <>
          <label className="dw-manage-range">
            <span>Time range</span>
            <select
              value={range}
              disabled={clearingBusy}
              onChange={(event) => setRange(event.target.value)}
            >
              <option value="hour">Last hour</option>
              <option value="day">Last 24 hours</option>
              <option value="week">Last 7 days</option>
              <option value="month">Last 30 days</option>
              <option value="all">All time</option>
            </select>
          </label>

          <section className="dw-manage-options">
            {ALL_SECTIONS.map((section) => (
              <label
                className="dw-manage-option"
                key={section}
              >
                <input
                  type="checkbox"
                  checked={selected.includes(section)}
                  disabled={clearingBusy}
                  onChange={() => toggle(section)}
                />
                <span>
                  {section}
                  <small>{SECTIONS[section].about}</small>
                </span>
              </label>
            ))}
          </section>

          <DataClearingForm
            selected={selected}
            range={range}
            accountId={verifiedId ?? ""}
            onCleared={() => setSelected([])}
            onCancel={onBack}
            onBusyChange={setClearingBusy}
          />
        </>
      )}
    </dialog>
  );
}
