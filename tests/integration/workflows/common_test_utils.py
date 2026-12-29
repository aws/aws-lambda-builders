import os
import shutil
import tempfile
from zipfile import ZipFile


def folder_should_not_contain_files(folder, files):
    for f in files:
        if does_folder_contain_file(folder, f):
            return False
    return True


def does_folder_contain_all_files(folder, files):
    for f in files:
        if not does_folder_contain_file(folder, f):
            return False
    return True


def does_folder_contain_file(folder, file):
    return os.path.exists(os.path.join(folder, file))


def does_zip_contain_all_files(zip_path, files):
    with ZipFile(zip_path) as z:
        zip_names = set(z.namelist())
        return set(files).issubset(zip_names)


def copy_test_project(test_case, name, *siblings):
    """Copy only the writable project and its relative file: dependencies for this test."""
    temp_dir = tempfile.mkdtemp()
    test_case.addCleanup(shutil.rmtree, temp_dir)
    for project in (name, *siblings):
        shutil.copytree(os.path.join(test_case.TEST_DATA_FOLDER, project), os.path.join(temp_dir, project))
    return os.path.join(temp_dir, name)
