"""An in-memory IMAP server with folders, for the mail poller tests."""


class FakeImap:
    def __init__(self, messages=(), fail_copy=False, missing=(), folders=None):
        self.next_uid = 0
        self.fetched = []
        self.folders = folders if folders is not None else {}
        self.folders.setdefault("INBOX", {})
        for raw in messages:
            self.add("INBOX", raw)
        self.current = "INBOX"
        self.deleted = set()
        self.fail_copy = fail_copy
        self.missing = set(missing)

    @property
    def inbox(self):
        return self.folders["INBOX"]

    def add(self, folder, raw):
        self.next_uid += 1
        self.folders.setdefault(folder, {})[str(self.next_uid).encode()] = raw

    def logout(self):
        return "BYE", [b""]

    def select(self, folder):
        if folder not in self.folders:
            return "NO", [b"no such mailbox"]
        self.current = folder
        self.deleted = set()
        return "OK", [str(len(self.folders[folder])).encode()]

    def create(self, folder):
        if folder in self.missing:
            return "NO", [b"cannot create"]
        self.folders.setdefault(folder, {})
        return "OK", [b""]

    def status(self, folder, what):
        if folder in self.missing:
            return "NO", [b"no such mailbox"]
        return "OK", [b"(MESSAGES 0)"]

    def expunge(self):
        box = self.folders[self.current]
        for uid in self.deleted:
            box.pop(uid, None)
        self.deleted.clear()
        return "OK", [b""]

    def uid(self, command, *args):
        box = self.folders[self.current]
        if command == "search":
            return "OK", [b" ".join(sorted(box))]
        if command == "fetch":
            self.fetched.append(self.current)
            return "OK", [(b"1 (RFC822 {1}", box[args[0]]), b")"]
        if command == "copy":
            if self.fail_copy:
                return "NO", [b"copy failed"]
            self.add(args[1], box[args[0]])
            return "OK", [b""]
        if command == "store":
            self.deleted.add(args[0])
            return "OK", [b""]
        raise AssertionError(command)
