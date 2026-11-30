- Assign the *SPMS / Consultation* group to users who can read the
  verification results, and *SPMS / Responsible* to the users allowed to work
  with them and with the generated credit and debit notes. Only
  *Responsible* can delete a result (its lines and errors go with it), and
  never from the screens: deletion is reserved to scripted clean-ups, and a
  result carried by a live credit or debit note refuses it until that note
  is cancelled.
- The polling scheduled action (*SPMS: get verification results from the
  CCF*, under *Settings → Technical → Automation → Scheduled Actions*)
  runs at the interval set on it. It creates the expected result record of
  every posted invoice sent to SPMS that has no definitive verification result
  yet, and asks the CCF about each waiting record in its own queue job,
  with each company's own SPMS credentials, so a database where nothing
  was sent makes no calls. Every answer of the CCF — including a
  transport failure — is written on the result record; a job fails only
  on a software failure, stays visible under *Queue → Jobs*, and the
  next run re-activates that same job rather than queueing another.
  These jobs go behind every other waiting job, so a CCF that does not
  answer holds up the rest of the queue for one question at most. They
  run on the job channel `root.spms_verification`, which the module
  creates: give it its capacity in the `channels` line of the Odoo
  configuration, `root.spms_verification:1` for one question at a
  time; a channel left out of that line runs within the capacity of
  `root`. To pause the polling, deactivate the scheduled action — never
  uninstall the module just to stop the calls.
- Set the *SPMS Adjustment Limit* on the company (SPMS page of the
  company form, visible to users with *Administration / Settings*): the
  largest difference,
  taxes included, between the official value and the draft credit or
  debit note that is written on its tax line. A larger difference holds
  the result in *Error* for review instead of generating the note; raise
  the limit only when a larger difference is legitimate and strictly
  necessary.
- Keep the tax rounding method of the company (*Accounting → Settings →
  Taxes → Rounding Method*) on *Round Globally*: the CCF computes the tax
  once on the invoice total, and per-line rounding drifts away from it by
  more than a cent on long credit notes, which then hold in *Error*.
