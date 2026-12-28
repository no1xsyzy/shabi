from uuid import UUID

from pydantic import BaseModel, Field
from shabi_core import StorageActor


class Limits(BaseModel):
    ratio: float = Field(default=10, ge=0, allow_inf_nan=False)
    days: float = Field(default=7, ge=0, allow_inf_nan=False)


class Transfer(BaseModel):
    title: str
    source: str = Field(repr=False)
    progress: float = 0
    uploaded: int = 0
    downloaded: int = 0
    size: int = 0
    seconds: int = 0
    complete: bool = False
    stopped: bool = False
    paused: bool = False
    cache_id: UUID | None = None
    transferring: int = Field(default=0, exclude=True)
    status: str = "Queued"
    rate: int = Field(default=0, exclude=True)
    upload_rate: int = Field(default=0, exclude=True)
    peers: int = Field(default=0, exclude=True)
    active: bool = Field(default=False, exclude=True)

    @property
    def ratio(self):
        # A pre-existing complete file may not have a download history.
        denominator = self.downloaded or (self.size if self.complete else 0)
        return self.uploaded / denominator if denominator else 0.0

    def reached(self, limits: Limits) -> str | None:
        if self.complete:
            if self.ratio >= limits.ratio:
                return "Ratio limit reached"
            if self.seconds >= limits.days * 86400:
                return "Time limit reached"
        return None

    @property
    def phase(self) -> str:
        if self.paused:
            return "Paused"
        if self.stopped:
            return "Completed"
        if self.status == "Downloading metadata":
            return "Metadata"
        return self.status

    def idle(self):
        self.active = False
        self.rate = self.upload_rate = self.peers = self.transferring = 0

    def sample(self, handle, limits: Limits):
        import libtorrent as lt

        status = handle.status()
        if self.paused:
            self.idle()
            return status
        if status.errc.value():
            self.status = "Transfer error"
            raise RuntimeError(status.errc.message())
        self.progress = status.progress
        self.downloaded = status.all_time_download
        self.uploaded = status.all_time_upload
        self.seconds = int(status.seeding_duration.total_seconds())
        self.size = status.total_wanted
        # The monitor derives both peer counts from a single snapshot of live peers.
        self.rate = status.download_payload_rate
        self.upload_rate = status.upload_payload_rate
        if status.is_seeding and status.has_metadata:
            self.complete = True
            self.progress = 1
            reason = self.reached(limits)
            if reason and (not self.stopped or not status.paused):
                # A paused auto-managed torrent could be resumed by the queue.
                handle.unset_flags(lt.torrent_flags.auto_managed)
                handle.pause()
                self.stopped = True
                status = handle.status()
            elif not reason and self.stopped:
                handle.set_flags(lt.torrent_flags.auto_managed)
                handle.resume()
                self.stopped = False
                status = handle.status()
            self.status = reason or ("Queued" if status.paused else "Seeding")
        else:
            self.status = str(status.state).replace("_", " ").capitalize()
        self.active = (
            not status.paused
            and not self.stopped
            and (status.announcing_to_trackers or status.announcing_to_dht)
        )
        if self.stopped or status.paused:
            self.idle()
        return status


class Transfers(BaseModel):
    limits: Limits = Field(default_factory=Limits)
    entries: dict[UUID, Transfer] = Field(default_factory=dict)

    def save(self, storage: StorageActor):
        storage.write_state("bt.transfers", self.model_dump_json(indent=2).encode())
