"""Route explicitly between the online application and the evaluation database."""


def online(storage):
    return getattr(storage, "source", storage)


def evaluation(storage):
    if getattr(storage, "online_only", False) and not hasattr(storage, "evaluation"):
        raise RuntimeError("独立评测库未连接")
    return getattr(storage, "evaluation", storage)
