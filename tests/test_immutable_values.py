"""Immutable value classes behave like frozen dataclasses without importing dataclasses on the start path."""
import copy
import pickle
from pathlib import Path

import pytest

from apk_starter.apkinfo import ApkInfo
from apk_starter.paths import Paths
from apk_starter.settings import AppSettings, Settings
from apk_starter.splits import SplitSet

PKG = "org.example.demo"


def _paths():
    return Paths(Path("/d"), Path("/c"), Path("/p"))


def _apk_info():
    return ApkInfo(Path("/x/a.apk"), PKG, "Demo", "1.2", 7, 21, 34, None,
                   ("filter",), ("text/plain",), ("android.permission.INTERNET",), True, True)


def _settings():
    return Settings(apps={PKG: AppSettings(titlebar="system", debug=True, denied=("contacts",), sdk=35)},
                    default_titlebar="system", aurora_updates=True)


def _split_set():
    return SplitSet(PKG, Path("/x/base.apk"), (("config.x86_64", Path("/x/split.apk")),))


VALUES = [_paths, _apk_info, AppSettings, Settings, _split_set]


@pytest.mark.parametrize("make", VALUES)
def test_value_objects_are_immutable_for_assignment_and_deletion(make):
    obj = make()
    for field in obj.__slots__:
        with pytest.raises(AttributeError):
            setattr(obj, field, None)
        with pytest.raises(AttributeError):
            delattr(obj, field)
    with pytest.raises(AttributeError):
        del obj.nonexistent_field


@pytest.mark.parametrize("make", VALUES)
@pytest.mark.parametrize("clone", [copy.copy, copy.deepcopy, lambda o: pickle.loads(pickle.dumps(o))])
def test_value_objects_copy_and_pickle(make, clone):
    obj = make()
    other = clone(obj)
    assert type(other) is type(obj)
    assert other == obj
    assert repr(other) == repr(obj)
    for field in obj.__slots__:
        with pytest.raises(AttributeError):
            setattr(other, field, None)
        with pytest.raises(AttributeError):
            delattr(other, field)


def test_deepcopy_breaks_inner_mutable_state_but_shallow_copy_shares_it():
    s = _settings()
    shallow, deep = copy.copy(s), copy.deepcopy(s)
    assert shallow == s and deep == s
    assert shallow.apps is s.apps and deep.apps is not s.apps


def test_split_set_is_hashable_and_usable_in_sets():
    a, b = _split_set(), _split_set()
    assert hash(a) == hash(b) and len({a, b}) == 1
    assert SplitSet(PKG, Path("/x/base.apk"), ()) != a
