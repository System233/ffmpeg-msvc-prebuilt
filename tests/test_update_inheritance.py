"""Published same-series recipe inheritance is based on actual Git objects."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from ffbuild import catalog, updates
from ffbuild.recipe import rows_for, tree_hash
from ffbuild.spec import read_spec, validate_repair_declaration
from ffbuild.targets import load_targets
from ffbuild.generation import generate_ports
from native_fixture import release_record


class InheritPublishedRecipe(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/"repo"
        self.root.mkdir()
        self.data=Path(self.tmp.name)/"data"
        self.git("init","-q","-b","main")
        self.git("config","user.name","Test")
        self.git("config","user.email","test@example.invalid")
        (self.root/"ffmpeg").mkdir()
        (self.root/"patches/8.x").mkdir(parents=True)
        self.write("base",{"build":{"base_options":"--enable-pic"},"features":{"example":{"flag":"--enable-example"}}})
        self.write("8.1",{"extends":"base","patches":[]})
        self.write("8.1.3",{"extends":"8.1","patches":["8.x/0001-published.patch"],
                            "source":{"method":"git","repo":"ffmpeg/ffmpeg","ref":"n8.1.3","sha512":"a"*128},
                            "build":{"base_options":"--enable-pic --enable-debug"},
                            "features":{"example":None}})
        self.patch=self.root/"patches/8.x/0001-published.patch"
        self.patch.write_text("published patch",encoding="utf-8")
        self.git("add",".")
        self.git("commit","-qm","published recipe")
        self.published=self.git("rev-parse","HEAD")
        port,=generate_ports(["8.1.3"],output=Path(self.tmp.name)/"ports")
        rows=rows_for("8.1.3",tree_hash(port),targets=load_targets(),date="2026-12-01")
        catalog.register_release(self.data,[release_record(row,count=len(rows)) for row in rows])
        self.tag="ffmpeg-8.1.3-261201"
        self.git("tag","-a",self.tag,"-m","fixture publication")
        # Unpublished changes to the predecessor and its family must not
        # replace the published recipe that new versions inherit.
        self.write("8.1",{"extends":"base","patches":[],"build":{"debug":{"options":"--enable-debug"}}})
        old=yaml.safe_load((self.root/"ffmpeg/8.1.3.yaml").read_text())
        old["patches"]=[]
        self.write("8.1.3",old)
        self.git("add",".")
        self.git("commit","-qm","unpublished changes")
        self.base=self.git("rev-parse","HEAD")
        context=patch.object(updates,"ROOT",self.root)
        context.start()
        self.addCleanup(context.stop)

    def git(self,*args):
        return subprocess.check_output(["git",*args],cwd=self.root,text=True,stderr=subprocess.DEVNULL).strip()

    def write(self,version,cfg):
        (self.root/"ffmpeg"/(version+".yaml")).write_text(yaml.safe_dump(cfg),encoding="utf-8")

    def test_exact_published_snapshot_no_inheritance_chain(self):
        predecessor=updates.published_predecessor("8.1.4",data=self.data)
        self.assertEqual(("8.1.3",self.tag),predecessor)
        inherited=updates.inherited_recipe("8.1.4",predecessor,self.base,source_root=self.root,data=self.data)
        doc=updates._proposal_documents("8.1.4","b"*128,inherited=inherited)["8.1.4"]
        validate_repair_declaration(doc)
        self.assertEqual("8.1",doc["extends"])
        self.assertEqual(["8.x/0001-published.patch"],doc["patches"])
        self.write("8.1.4",doc)
        effective,_=read_spec("8.1.4",directory=self.root/"ffmpeg")
        self.assertEqual("b"*128,effective.pop("source")["sha512"])
        effective.pop("extends")
        self.assertEqual(inherited,effective)
        self.assertEqual(self.base,self.git("rev-parse","HEAD"))

    def test_wrong_family_and_flagged_or_incomplete_release_not_selected(self):
        self.assertIsNone(updates.published_predecessor("8.2.1",data=self.data))
        shard=catalog.load_shard(self.data,"releases","8.1.3")
        # Partial modern publication is not an eligible inheritance source.
        shard["releases"][0]["variants"].pop(next(iter(shard["releases"][0]["variants"])))
        catalog.write_json(catalog.shard_path(self.data,"releases","8.1.3"),shard)
        self.assertIsNone(updates.published_predecessor("8.1.4",data=self.data))
        with self.assertRaisesRegex(ValueError,"eligible published"):
            updates.inherited_recipe("8.1.4",("8.1.3",self.tag),self.base,source_root=self.root,data=self.data)

    def test_changed_published_patch_is_not_silently_copied(self):
        self.patch.write_text("changed bytes",encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"patch differs"):
            updates.inherited_recipe("8.1.4",("8.1.3",self.tag),self.base,
                                     source_root=self.root,data=self.data)

    def test_provenance_trailer_is_narrow(self):
        msg="feat(ffmpeg): propose 8.1.4 build spec"
        self.assertEqual(("8.1.3",self.tag),updates.proposal_source("8.1.4",msg+"\n\nRecipe-Source: "+self.tag))
        self.assertIsNone(updates.proposal_source("8.1.4",msg))
        for trailer in ("\nanything else","\n\nRecipe-Source: ffmpeg-8.2.1-261201",
                        "\n\nRecipe-Source: "+self.tag+"\nextra"):
            with self.assertRaises(ValueError):
                updates.proposal_source("8.1.4",msg+trailer)


if __name__=="__main__":
    unittest.main()
